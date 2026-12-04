use qbt_engine::run::RunProgress;
use std::path::PathBuf;
use std::time::{Duration, Instant};

const INTERVAL: Duration = Duration::from_millis(250);

/// The worker owns the destination and samples this replaceable snapshot.
pub struct ProgressFile {
    path: Option<PathBuf>,
    last_update: Option<Instant>,
}

impl ProgressFile {
    pub fn from_environment() -> Self {
        Self {
            path: std::env::var_os("QBT_PROGRESS_FILE").map(PathBuf::from),
            last_update: None,
        }
    }

    pub fn enabled(&self) -> bool {
        self.path.is_some()
    }

    pub fn trial(&mut self, progress: RunProgress) {
        if progress.completed == progress.total {
            self.last_update = None;
        }
        self.write("simulating", Some(progress));
    }

    pub fn simulation(&mut self, progress: RunProgress) {
        // The next stage covers metrics and rendering after measured work, and
        // only the worker can declare the run successfully published.
        if progress.completed < progress.total {
            self.write("simulating", Some(progress));
        }
    }

    pub fn rendering(&mut self) {
        self.write("rendering", None);
    }

    fn write(&mut self, stage: &str, progress: Option<RunProgress>) {
        let Some(path) = &self.path else { return };
        let now = Instant::now();
        if progress.is_some()
            && self
                .last_update
                .is_some_and(|last| now.duration_since(last) < INTERVAL)
        {
            return;
        }
        self.last_update = Some(now);
        let snapshot = serde_json::json!({ "stage": stage, "work": progress });
        let temporary = path.with_extension("tmp");
        if let Err(error) = std::fs::write(&temporary, snapshot.to_string())
            .and_then(|()| std::fs::rename(&temporary, path))
        {
            eprintln!("Could not write progress snapshot: {error}");
        }
    }
}
