use crate::manifest::{bars_hash, distinct_paths, executable_hash};
use anyhow::{Context, Result, ensure};
use argh::FromArgs;
use qbt_engine::{
    data::PriceSeries,
    search::{MAX_WORKERS, SearchDataset},
    stress::{StressOutput, StressSpec, run_stress},
};
use std::{
    fs::{self, File},
    io::ErrorKind,
    path::{Path, PathBuf},
    sync::atomic::{AtomicUsize, Ordering},
};

/// Simulate cost shocks and seeded historical resamples
#[derive(FromArgs)]
#[argh(subcommand, name = "stress")]
pub struct StressArgs {
    /// input CSV or Parquet file (OHLCV)
    #[argh(option)]
    input: PathBuf,
    /// stress specification JSON path
    #[argh(option)]
    spec: PathBuf,
    /// new output JSON path
    #[argh(option)]
    output: PathBuf,
    /// optional new HTML report path
    #[argh(option)]
    report: Option<PathBuf>,
    /// number of parallel bootstrap workers
    #[argh(option, default = "1")]
    workers: usize,
}

impl StressArgs {
    pub fn execute(&self) -> Result<()> {
        distinct_paths(&[
            Some(&self.input),
            Some(&self.spec),
            Some(&self.output),
            self.report.as_deref(),
        ])?;
        ensure!(
            (1..=MAX_WORKERS).contains(&self.workers),
            "workers must be between 1 and {MAX_WORKERS}"
        );
        for path in std::iter::once(self.output.as_path()).chain(self.report.as_deref()) {
            ensure!(
                !path.try_exists()?,
                "Choose a new stress output path: {}",
                path.display()
            );
        }
        let spec: StressSpec = serde_json::from_reader(File::open(&self.spec)?)
            .context("Read stress specification")?;
        let series =
            PriceSeries::from_path_with(&self.input, "DATA".to_owned(), spec.config.timeframe)?;
        let executable_xxh3_128 = executable_hash()?;
        let outcome = run_stress(&spec, &series, self.workers)?;
        let output = StressOutput {
            version: 1,
            spec,
            executable_xxh3_128,
            outcome,
            quantile_convention: "nearest-rank",
            dataset: SearchDataset {
                bars_xxh3_128: bars_hash(&series),
                rows: series.len(),
                start: series.bars[0].timestamp,
                end: series.bars[series.len() - 1].timestamp,
                quote_currency: None,
            },
        };
        let json = serde_json::to_vec_pretty(&output)?;
        let report = self
            .report
            .as_ref()
            .map(|_| qbt_report::stress::render_html(&output));
        let json = StagedOutput::new(&self.output, &json)?;
        let report = self
            .report
            .as_ref()
            .zip(report)
            .map(|(path, html)| StagedOutput::new(path, html.as_bytes()))
            .transpose()?;
        publish_outputs(&json, report.as_ref())
    }
}

struct StagedOutput<'a> {
    path: &'a Path,
    directory: PathBuf,
    file: PathBuf,
}

impl<'a> StagedOutput<'a> {
    fn new(path: &'a Path, content: &[u8]) -> Result<Self> {
        let parent = path
            .parent()
            .filter(|p| !p.as_os_str().is_empty())
            .unwrap_or(Path::new("."));
        let mut builder = fs::DirBuilder::new();
        #[cfg(unix)]
        {
            use std::os::unix::fs::DirBuilderExt;
            builder.mode(0o700);
        }
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        for _ in 0..128 {
            let n = NEXT.fetch_add(1, Ordering::Relaxed);
            let directory = parent.join(format!(".qbt-stress-{}-{n}", std::process::id()));
            match builder.create(&directory) {
                Ok(()) => {
                    let staged = Self {
                        path,
                        file: directory.join("artifact"),
                        directory,
                    };
                    fs::write(&staged.file, content)
                        .with_context(|| format!("Stage {}", path.display()))?;
                    return Ok(staged);
                }
                Err(error) if error.kind() == ErrorKind::AlreadyExists => continue,
                Err(error) => {
                    return Err(error).with_context(|| format!("Stage {}", path.display()));
                }
            }
        }
        anyhow::bail!("Could not find a staging directory for {}", path.display());
    }

    fn publish(&self) -> Result<()> {
        // A same-filesystem hard link publishes a complete file without the
        // destination replacement that a portable rename would permit.
        fs::hard_link(&self.file, self.path)
            .with_context(|| format!("Choose a new stress output path: {}", self.path.display()))
    }

    fn remove_published(&self) -> Result<()> {
        // Do not remove a replacement path if another operation changed it.
        match same_file::is_same_file(&self.file, self.path) {
            Ok(true) => fs::remove_file(self.path)?,
            Ok(false) => {}
            Err(error) if error.kind() == ErrorKind::NotFound => {}
            Err(error) => return Err(error.into()),
        }
        Ok(())
    }
}

impl Drop for StagedOutput<'_> {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.file);
        let _ = fs::remove_dir(&self.directory);
    }
}

fn publish_outputs(json: &StagedOutput<'_>, report: Option<&StagedOutput<'_>>) -> Result<()> {
    // JSON is the primary output and is published last. The files are
    // individually atomic, not an atomic pair (e.g. on sudden process exit).
    if let Some(report) = report {
        report.publish()?;
        if let Err(error) = json.publish() {
            if let Err(cleanup) = report.remove_published() {
                return Err(error.context(format!(
                    "Also failed to remove {}: {cleanup}",
                    report.path.display()
                )));
            }
            return Err(error);
        }
        Ok(())
    } else {
        json.publish()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn output_collision_preserves_existing_file_and_rolls_back() -> Result<()> {
        let name = std::env::temp_dir().join(format!(
            "qbt-stress-publish-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)?
                .as_nanos()
        ));
        let sandbox = StagedOutput::new(&name, b"")?;
        let json_path = sandbox.directory.join("out.json");
        let html_path = sandbox.directory.join("out.html");
        let json = StagedOutput::new(&json_path, b"json")?;
        let html = StagedOutput::new(&html_path, b"html")?;

        fs::write(&html_path, b"other report")?;
        assert!(publish_outputs(&json, Some(&html)).is_err());
        assert_eq!(fs::read(&html_path)?, b"other report");
        assert!(!json_path.exists());
        fs::remove_file(&html_path)?;

        fs::write(&json_path, b"other result")?;
        assert!(publish_outputs(&json, Some(&html)).is_err());
        assert_eq!(fs::read(&json_path)?, b"other result");
        assert!(!html_path.exists());
        fs::remove_file(&json_path)?;

        publish_outputs(&json, Some(&html))?;
        assert_eq!(fs::read(&json_path)?, b"json");
        assert_eq!(fs::read(&html_path)?, b"html");
        fs::remove_file(&json_path)?;
        fs::remove_file(&html_path)?;
        Ok(())
    }
}
