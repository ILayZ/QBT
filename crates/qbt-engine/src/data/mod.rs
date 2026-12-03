use anyhow::{Context, Result, bail, ensure};
use chrono::{DateTime, Duration, NaiveDateTime, Utc};
use polars::prelude::*;
use serde::{Deserialize, Serialize};
use std::fmt;
use std::path::Path;
use std::str::FromStr;
use std::sync::Arc;

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize, Deserialize)]
pub enum Timeframe {
    #[serde(rename = "1m")]
    M1,
    #[serde(rename = "5m")]
    M5,
    #[serde(rename = "15m")]
    M15,
    #[serde(rename = "30m")]
    M30,
    #[default]
    #[serde(rename = "1h")]
    H1,
    #[serde(rename = "4h")]
    H4,
    #[serde(rename = "1d")]
    D1,
}

impl Timeframe {
    const ALL: [Self; 7] = [
        Self::M1,
        Self::M5,
        Self::M15,
        Self::M30,
        Self::H1,
        Self::H4,
        Self::D1,
    ];
    const SECONDS_PER_DAY: i64 = 86_400;

    fn as_str(self) -> &'static str {
        match self {
            Self::M1 => "1m",
            Self::M5 => "5m",
            Self::M15 => "15m",
            Self::M30 => "30m",
            Self::H1 => "1h",
            Self::H4 => "4h",
            Self::D1 => "1d",
        }
    }

    pub fn seconds(self) -> i64 {
        match self {
            Self::M1 => 60,
            Self::M5 => 300,
            Self::M15 => 900,
            Self::M30 => 1_800,
            Self::H1 => 3_600,
            Self::H4 => 14_400,
            Self::D1 => Self::SECONDS_PER_DAY,
        }
    }

    pub fn bars_per_day(self) -> u32 {
        (Self::SECONDS_PER_DAY / self.seconds()) as u32
    }

    pub fn bars_per_year(self) -> f64 {
        f64::from(365 * self.bars_per_day())
    }

    pub fn is_hourly(&self) -> bool {
        *self == Self::H1
    }

    pub fn detect(series: &PriceSeries) -> Result<Self> {
        let [first, second, ..] = series.bars.as_slice() else {
            bail!("At least two bars are required to detect a timeframe");
        };
        let gap = second.timestamp - first.timestamp;
        Self::ALL
            .into_iter()
            .find(|timeframe| gap == Duration::seconds(timeframe.seconds()))
            .with_context(|| {
                format!(
                    "Unsupported bar gap from {} to {}",
                    first.timestamp, second.timestamp
                )
            })
    }
}

impl FromStr for Timeframe {
    type Err = anyhow::Error;

    fn from_str(value: &str) -> Result<Self> {
        Self::ALL
            .into_iter()
            .find(|timeframe| timeframe.as_str() == value)
            .with_context(|| {
                format!("Unsupported timeframe {value:?}. Expected 1m, 5m, 15m, 30m, 1h, 4h or 1d")
            })
    }
}

impl fmt::Display for Timeframe {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        formatter.write_str(self.as_str())
    }
}

/// OHLCV bar data
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Bar {
    pub timestamp: DateTime<Utc>,
    pub open: f64,
    pub high: f64,
    pub low: f64,
    pub close: f64,
    pub volume: f64,
}

impl Bar {
    pub fn typical_price(&self) -> f64 {
        (self.high + self.low + self.close) / 3.0
    }
}

/// Price series for a symbol
#[derive(Debug, Clone)]
pub struct PriceSeries {
    pub symbol: String,
    pub bars: Vec<Bar>,
}

impl PriceSeries {
    /// Validate a single series of consecutive hourly OHLCV bars.
    pub fn validate(&self) -> Result<()> {
        self.validate_with(Timeframe::H1)
    }

    pub fn validate_with(&self, timeframe: Timeframe) -> Result<()> {
        self.validate_spacing(timeframe, false)?;
        self.validate_values()
    }

    /// Validate bar order and values, allowing gaps that are whole multiples of the timeframe.
    pub fn validate_gaps_allowed(&self, timeframe: Timeframe) -> Result<()> {
        self.validate_spacing(timeframe, true)?;
        self.validate_values()
    }

    fn validate_spacing(&self, timeframe: Timeframe, allow_gaps: bool) -> Result<()> {
        ensure!(!self.is_empty(), "Price series has no bars");
        let step = Duration::seconds(timeframe.seconds());
        let step_nanos = timeframe.seconds() * 1_000_000_000;
        for (i, pair) in self.bars.windows(2).enumerate() {
            let [previous, next] = [pair[0].timestamp, pair[1].timestamp];
            let position = i + 2;
            ensure!(
                next != previous,
                "Bar {position}: duplicate timestamp {next}"
            );
            ensure!(
                next > previous,
                "Bar {position}: timestamp {next} is out of order after {previous}"
            );
            let gap = next - previous;
            let spaced = if allow_gaps {
                gap.num_nanoseconds()
                    .is_some_and(|nanos| nanos % step_nanos == 0)
            } else {
                gap == step
            };
            if !spaced {
                let interval = if timeframe.is_hourly() {
                    "hourly"
                } else {
                    timeframe.as_str()
                };
                bail!(
                    "Bar {position}: expected consecutive {interval} bars, found {previous} followed by {next}"
                );
            }
        }
        Ok(())
    }

    fn validate_values(&self) -> Result<()> {
        for (i, bar) in self.bars.iter().enumerate() {
            let position = i + 1;
            for (name, value) in [
                ("open", bar.open),
                ("high", bar.high),
                ("low", bar.low),
                ("close", bar.close),
            ] {
                ensure!(
                    value.is_finite() && value > 0.0,
                    "Bar {position}: {name} must be finite and positive (found {value})"
                );
            }
            ensure!(
                bar.low <= bar.open.min(bar.close) && bar.high >= bar.open.max(bar.close),
                "Bar {position}: low and high must bound open and close"
            );
            ensure!(
                bar.volume.is_finite() && bar.volume >= 0.0,
                "Bar {position}: volume must be finite and nonnegative (found {})",
                bar.volume
            );
        }
        Ok(())
    }

    /// Load and validate OHLCV data. A .parquet extension selects Parquet.
    pub fn from_path(path: &Path, symbol: String) -> Result<Self> {
        Self::from_path_with(path, symbol, Timeframe::H1)
    }

    pub fn from_path_with(path: &Path, symbol: String, timeframe: Timeframe) -> Result<Self> {
        let series = Self::from_path_unvalidated(path, symbol)?;
        series.validate_with(timeframe)?;
        Ok(series)
    }

    /// Load OHLCV data before its bar spacing is known.
    pub fn from_path_unvalidated(path: &Path, symbol: String) -> Result<Self> {
        if path
            .extension()
            .and_then(|ext| ext.to_str())
            .is_some_and(|ext| ext.eq_ignore_ascii_case("parquet"))
        {
            Self::from_parquet(path, symbol)
        } else {
            Self::from_csv(path, symbol)
        }
    }

    pub fn len(&self) -> usize {
        self.bars.len()
    }

    pub fn is_empty(&self) -> bool {
        self.bars.is_empty()
    }

    pub fn closes(&self) -> Vec<f64> {
        self.bars.iter().map(|b| b.close).collect()
    }

    pub fn opens(&self) -> Vec<f64> {
        self.bars.iter().map(|b| b.open).collect()
    }

    pub fn returns(&self) -> Vec<f64> {
        self.bars
            .windows(2)
            .map(|w| (w[1].close - w[0].close) / w[0].close)
            .collect()
    }

    pub fn log_returns(&self) -> Vec<f64> {
        self.bars
            .windows(2)
            .map(|w| (w[1].close / w[0].close).ln())
            .collect()
    }

    pub fn to_dataframe(&self) -> Result<DataFrame> {
        let timestamps: Vec<i64> = self
            .bars
            .iter()
            .map(|b| b.timestamp.timestamp_millis())
            .collect();
        let opens: Vec<f64> = self.bars.iter().map(|b| b.open).collect();
        let highs: Vec<f64> = self.bars.iter().map(|b| b.high).collect();
        let lows: Vec<f64> = self.bars.iter().map(|b| b.low).collect();
        let closes: Vec<f64> = self.bars.iter().map(|b| b.close).collect();
        let volumes: Vec<f64> = self.bars.iter().map(|b| b.volume).collect();

        Ok(DataFrame::new(vec![
            Series::new("timestamp", timestamps)
                .cast(&DataType::Datetime(TimeUnit::Milliseconds, None))?,
            Series::new("open", opens),
            Series::new("high", highs),
            Series::new("low", lows),
            Series::new("close", closes),
            Series::new("volume", volumes),
        ])?)
    }

    pub fn from_dataframe(df: DataFrame, symbol: String) -> Result<Self> {
        let timestamp_col = df.column("timestamp").context("Missing timestamp column")?;
        let open_col = numeric_column(&df, "open")?;
        let high_col = numeric_column(&df, "high")?;
        let low_col = numeric_column(&df, "low")?;
        let close_col = numeric_column(&df, "close")?;
        let volume_col = numeric_column(&df, "volume")?;

        let mut bars = Vec::with_capacity(df.height());
        for i in 0..df.height() {
            let get = |column: &Float64Chunked| {
                column
                    .get(i)
                    .with_context(|| format!("Bar {}: missing {}", i + 1, column.name()))
            };
            bars.push(Bar {
                timestamp: read_timestamp(timestamp_col, i)
                    .with_context(|| format!("Bar {}: invalid timestamp", i + 1))?,
                open: get(&open_col)?,
                high: get(&high_col)?,
                low: get(&low_col)?,
                close: get(&close_col)?,
                volume: get(&volume_col)?,
            });
        }

        Ok(Self { symbol, bars })
    }

    /// Load from CSV file
    pub fn from_csv(path: &Path, symbol: String) -> Result<Self> {
        // Preserve timestamp precision and identify the offending bar on parse errors.
        let timestamp = Schema::from_iter([Field::new("timestamp", DataType::String)]);
        let df = CsvReadOptions::default()
            .with_schema_overwrite(Some(Arc::new(timestamp)))
            .try_into_reader_with_file_path(Some(path.to_path_buf()))?
            .finish()?;
        Self::from_dataframe(df, symbol)
    }

    /// Load from Parquet file
    pub fn from_parquet(path: &Path, symbol: String) -> Result<Self> {
        let df = ParquetReader::new(std::fs::File::open(path)?).finish()?;
        Self::from_dataframe(df, symbol)
    }

    /// Save to Parquet
    pub fn to_parquet(&self, path: &Path) -> Result<()> {
        let mut df = self.to_dataframe()?;
        let mut file = std::fs::File::create(path)?;
        ParquetWriter::new(&mut file).finish(&mut df)?;
        Ok(())
    }
}

fn numeric_column(df: &DataFrame, name: &str) -> Result<Float64Chunked> {
    let column = df
        .column(name)
        .with_context(|| format!("Missing {name} column"))?;
    if let Ok(strings) = column.str() {
        let parsed = strings
            .into_iter()
            .enumerate()
            .map(|(i, value)| {
                value
                    .map(|value| {
                        value
                            .trim()
                            .parse::<f64>()
                            .with_context(|| format!("Bar {}: {name} must be numeric", i + 1))
                    })
                    .transpose()
            })
            .collect::<Result<Vec<_>>>()?;
        return Ok(Float64Chunked::from_iter_options(name, parsed.into_iter()));
    }
    ensure!(
        column.dtype().is_numeric() || column.dtype().is_decimal(),
        "{name} must be numeric"
    );
    Ok(column.cast(&DataType::Float64)?.f64()?.clone())
}

fn read_timestamp(column: &Series, index: usize) -> Result<DateTime<Utc>> {
    match column.dtype() {
        DataType::Datetime(unit, _) => {
            let value = column.datetime()?.get(index).context("missing value")?;
            match unit {
                TimeUnit::Milliseconds => DateTime::from_timestamp_millis(value),
                TimeUnit::Microseconds => DateTime::from_timestamp_micros(value),
                TimeUnit::Nanoseconds => Some(DateTime::from_timestamp_nanos(value)),
            }
            .context("timestamp is out of range")
        }
        DataType::String => {
            let value = column.str()?.get(index).context("missing value")?.trim();
            if let Ok(timestamp) = DateTime::parse_from_rfc3339(value) {
                return Ok(timestamp.with_timezone(&Utc));
            }
            // Older CSVs can omit the UTC offset or use a space separator.
            let value = value.replace(' ', "T");
            for format in [
                "%Y-%m-%dT%H:%M:%S%.f",
                "%Y-%m-%dT%H:%M",
                "%Y-%m-%dT%H%M%S%.f",
                "%Y-%m-%dT%H%M",
            ] {
                if let Ok(timestamp) = DateTime::parse_from_str(&value, &format!("{format}%#z")) {
                    return Ok(timestamp.with_timezone(&Utc));
                }
                if let Ok(timestamp) = NaiveDateTime::parse_from_str(&value, format) {
                    return Ok(timestamp.and_utc());
                }
            }
            bail!("expected an ISO 8601 datetime, found {value:?}")
        }
        _ => bail!("expected a datetime column or ISO 8601 datetime strings"),
    }
}

/// Multi-symbol data container
#[derive(Debug, Clone)]
pub struct MarketData {
    pub series: Vec<PriceSeries>,
}

impl MarketData {
    pub fn new() -> Self {
        Self { series: Vec::new() }
    }

    pub fn add(&mut self, series: PriceSeries) {
        self.series.push(series);
    }

    pub fn get(&self, symbol: &str) -> Option<&PriceSeries> {
        self.series.iter().find(|s| s.symbol == symbol)
    }

    pub fn symbols(&self) -> Vec<&str> {
        self.series.iter().map(|s| s.symbol.as_str()).collect()
    }

    pub fn align(&self) -> Result<AlignedData> {
        // Find common timestamp range
        let min_ts = self
            .series
            .iter()
            .filter_map(|s| s.bars.first().map(|b| b.timestamp))
            .max()
            .context("no data")?;
        let max_ts = self
            .series
            .iter()
            .filter_map(|s| s.bars.last().map(|b| b.timestamp))
            .min()
            .context("no data")?;

        // Filter each series to common range
        let mut aligned = Vec::new();
        for s in &self.series {
            let bars: Vec<Bar> = s
                .bars
                .iter()
                .filter(|b| b.timestamp >= min_ts && b.timestamp <= max_ts)
                .cloned()
                .collect();
            if !bars.is_empty() {
                aligned.push(PriceSeries {
                    symbol: s.symbol.clone(),
                    bars,
                });
            }
        }

        Ok(AlignedData {
            series: aligned,
            start: min_ts,
            end: max_ts,
        })
    }
}

#[derive(Debug, Clone)]
pub struct AlignedData {
    pub series: Vec<PriceSeries>,
    pub start: DateTime<Utc>,
    pub end: DateTime<Utc>,
}

impl Default for MarketData {
    fn default() -> Self {
        Self::new()
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use chrono::TimeZone;

    fn series_with_timestamps(timestamps: &[i64]) -> PriceSeries {
        PriceSeries {
            symbol: "TEST".into(),
            bars: timestamps
                .iter()
                .map(|&timestamp| Bar {
                    timestamp: Utc.timestamp_opt(timestamp, 0).unwrap(),
                    open: 100.0,
                    high: 100.0,
                    low: 100.0,
                    close: 100.0,
                    volume: 1.0,
                })
                .collect(),
        }
    }

    #[test]
    fn timeframe_strings_and_bar_counts() -> Result<()> {
        for (timeframe, name, seconds, bars_per_day, bars_per_year) in [
            (Timeframe::M1, "1m", 60, 1_440, 525_600.0),
            (Timeframe::M5, "5m", 300, 288, 105_120.0),
            (Timeframe::M15, "15m", 900, 96, 35_040.0),
            (Timeframe::M30, "30m", 1_800, 48, 17_520.0),
            (Timeframe::H1, "1h", 3_600, 24, 8_760.0),
            (Timeframe::H4, "4h", 14_400, 6, 2_190.0),
            (Timeframe::D1, "1d", 86_400, 1, 365.0),
        ] {
            assert_eq!(name.parse::<Timeframe>()?, timeframe);
            assert_eq!(timeframe.to_string(), name);
            let json = serde_json::to_string(&timeframe)?;
            assert_eq!(json, format!("\"{name}\""));
            assert_eq!(serde_json::from_str::<Timeframe>(&json)?, timeframe);
            assert_eq!(timeframe.seconds(), seconds);
            assert_eq!(timeframe.bars_per_day(), bars_per_day);
            assert_eq!(timeframe.bars_per_year(), bars_per_year);
        }
        assert!("auto".parse::<Timeframe>().is_err());
        Ok(())
    }

    #[test]
    fn timeframe_detection_uses_the_first_gap() -> Result<()> {
        assert_eq!(
            Timeframe::detect(&series_with_timestamps(&[0, 900, 3600]))?,
            Timeframe::M15
        );
        assert_eq!(
            Timeframe::detect(&series_with_timestamps(&[0, 86_400]))?,
            Timeframe::D1
        );
        assert!(Timeframe::detect(&series_with_timestamps(&[0])).is_err());
        assert!(Timeframe::detect(&series_with_timestamps(&[0, 420])).is_err());
        Ok(())
    }

    #[test]
    fn validates_spacing_at_the_selected_timeframe() -> Result<()> {
        let quarter_hourly = series_with_timestamps(&[0, 900, 1800]);
        quarter_hourly.validate_with(Timeframe::M15)?;
        assert_eq!(
            quarter_hourly
                .validate_with(Timeframe::H1)
                .unwrap_err()
                .to_string(),
            "Bar 2: expected consecutive hourly bars, found 1970-01-01 00:00:00 UTC followed by 1970-01-01 00:15:00 UTC"
        );

        let daily = series_with_timestamps(&[0, 86_400, 3 * 86_400]);
        assert!(
            daily
                .validate_with(Timeframe::D1)
                .unwrap_err()
                .to_string()
                .contains("Bar 3: expected consecutive 1d bars")
        );
        Ok(())
    }

    #[test]
    fn test_bar_calculations() {
        let bar = Bar {
            timestamp: Utc::now(),
            open: 100.0,
            high: 110.0,
            low: 95.0,
            close: 105.0,
            volume: 1000.0,
        };
        assert_eq!(bar.typical_price(), 103.33333333333333);
    }

    #[test]
    fn test_returns() {
        let bars = vec![
            Bar {
                timestamp: Utc.timestamp_opt(0, 0).unwrap(),
                open: 100.0,
                high: 100.0,
                low: 100.0,
                close: 100.0,
                volume: 100.0,
            },
            Bar {
                timestamp: Utc.timestamp_opt(3600, 0).unwrap(),
                open: 105.0,
                high: 105.0,
                low: 105.0,
                close: 105.0,
                volume: 100.0,
            },
            Bar {
                timestamp: Utc.timestamp_opt(7200, 0).unwrap(),
                open: 99.0,
                high: 99.0,
                low: 99.0,
                close: 99.0,
                volume: 100.0,
            },
        ];
        let series = PriceSeries {
            symbol: "TEST".into(),
            bars,
        };
        let rets = series.returns();
        assert_eq!(rets.len(), 2);
        assert!((rets[0] - 0.05).abs() < 1e-10);
        assert!((rets[1] - (-0.057142857)).abs() < 1e-6);
    }
}
