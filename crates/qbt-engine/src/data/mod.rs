use anyhow::{Context, Result, bail, ensure};
use arrow_array::{
    Array, ArrayRef, Float64Array, RecordBatch, StringArray, TimestampMicrosecondArray,
    TimestampMillisecondArray, TimestampNanosecondArray, TimestampSecondArray,
};
use arrow_array::{cast::AsArray, types::Float64Type};
use arrow_cast::cast;
use arrow_schema::{DataType, Field, Schema, TimeUnit};
use chrono::{DateTime, Duration, NaiveDateTime, SecondsFormat, Utc};
use parquet::arrow::{ArrowWriter, ProjectionMask, arrow_reader::ParquetRecordBatchReaderBuilder};
use parquet::basic::Compression;
use parquet::file::properties::WriterProperties;
use serde::{Deserialize, Serialize};
use std::fmt;
use std::path::Path;
use std::str::FromStr;
use std::sync::Arc;

const MAX_PARQUET_ROWS: usize = 10_000_000;
const OHLCV_COLUMNS: [&str; 6] = ["timestamp", "open", "high", "low", "close", "volume"];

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
    pub(crate) fn validate_gap(
        self,
        previous: DateTime<Utc>,
        next: DateTime<Utc>,
        position: usize,
        allow_gaps: bool,
    ) -> Result<()> {
        let gap = next - previous;
        let spaced = if allow_gaps {
            let step_nanos = self.seconds() * 1_000_000_000;
            gap.num_nanoseconds()
                .is_some_and(|nanos| nanos % step_nanos == 0)
        } else {
            gap == Duration::seconds(self.seconds())
        };
        if !spaced {
            let interval = if self.is_hourly() {
                "hourly"
            } else {
                self.as_str()
            };
            bail!(
                "Bar {position}: expected consecutive {interval} bars, found {previous} followed by {next}"
            );
        }
        Ok(())
    }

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

impl Bar {
    pub(crate) fn validate(&self, position: usize) -> Result<()> {
        for (name, value) in [
            ("open", self.open),
            ("high", self.high),
            ("low", self.low),
            ("close", self.close),
        ] {
            ensure!(
                value.is_finite() && value > 0.0,
                "Bar {position}: {name} must be finite and positive (found {value})"
            );
        }
        ensure!(
            self.low <= self.open.min(self.close) && self.high >= self.open.max(self.close),
            "Bar {position}: low and high must bound open and close"
        );
        ensure!(
            self.volume.is_finite() && self.volume >= 0.0,
            "Bar {position}: volume must be finite and nonnegative (found {})",
            self.volume
        );
        Ok(())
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
            timeframe.validate_gap(previous, next, position, allow_gaps)?;
        }
        Ok(())
    }

    fn validate_values(&self) -> Result<()> {
        for (i, bar) in self.bars.iter().enumerate() {
            bar.validate(i + 1)?;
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

    pub(crate) fn to_record_batch(&self) -> Result<RecordBatch> {
        let field = |name| Field::new(name, DataType::Float64, false);
        let schema = Arc::new(Schema::new(vec![
            Field::new(
                "timestamp",
                DataType::Timestamp(TimeUnit::Millisecond, None),
                false,
            ),
            field("open"),
            field("high"),
            field("low"),
            field("close"),
            field("volume"),
        ]));
        let timestamps = TimestampMillisecondArray::from(
            self.bars
                .iter()
                .enumerate()
                .map(|(i, bar)| millisecond_timestamp(bar.timestamp, i + 1))
                .collect::<Result<Vec<_>>>()?,
        );
        let values = |select: fn(&Bar) -> f64| -> ArrayRef {
            Arc::new(Float64Array::from_iter_values(self.bars.iter().map(select)))
        };
        Ok(RecordBatch::try_new(
            schema,
            vec![
                Arc::new(timestamps),
                values(|bar| bar.open),
                values(|bar| bar.high),
                values(|bar| bar.low),
                values(|bar| bar.close),
                values(|bar| bar.volume),
            ],
        )?)
    }

    /// Load from CSV file.
    pub fn from_csv(path: &Path, symbol: String) -> Result<Self> {
        let mut csv = csv::ReaderBuilder::new().flexible(true).from_path(path)?;
        let headers = csv.headers()?;
        let width = headers.len();
        let indices = required_column_indices(headers.iter())?;
        let [
            timestamp_col,
            open_col,
            high_col,
            low_col,
            close_col,
            volume_col,
        ] = indices.try_into().expect("six required columns");
        let mut bars = Vec::new();
        let mut row = csv::StringRecord::new();
        while csv.read_record(&mut row)? {
            let position = bars.len() + 1;
            ensure!(
                row.len() <= width,
                "Bar {position}: expected at most {width} fields, found {}",
                row.len()
            );
            let number = |column, name| {
                let text = row
                    .get(column)
                    .filter(|text| !text.trim().is_empty())
                    .with_context(|| format!("Bar {position}: missing {name}"))?;
                numeric_string(text, position, name)
            };
            let timestamp = row
                .get(timestamp_col)
                .filter(|text| !text.trim().is_empty())
                .context("missing value")
                .and_then(parse_timestamp_text)
                .with_context(|| format!("Bar {position}: invalid timestamp"))?;
            bars.push(Bar {
                timestamp,
                open: number(open_col, "open")?,
                high: number(high_col, "high")?,
                low: number(low_col, "low")?,
                close: number(close_col, "close")?,
                volume: number(volume_col, "volume")?,
            });
        }
        Ok(Self { symbol, bars })
    }

    /// Load from Parquet file.
    pub fn from_parquet(path: &Path, symbol: String) -> Result<Self> {
        let reader = ParquetRecordBatchReaderBuilder::try_new(std::fs::File::open(path)?)?;
        let count = checked_parquet_row_count(reader.metadata().file_metadata().num_rows())?;
        let root = reader.parquet_schema().root_schema();
        let indices = required_column_indices(root.get_fields().iter().map(|field| field.name()))?;
        let projection = ProjectionMask::roots(reader.parquet_schema(), indices);
        let mut bars = Vec::new();
        for batch in reader.with_projection(projection).build()? {
            append_batch(&batch?, &mut bars)?;
            ensure!(
                bars.len() <= count,
                "Parquet row count: expected {count}, read {}",
                bars.len()
            );
        }
        ensure!(
            bars.len() == count,
            "Parquet row count: expected {count}, read {}",
            bars.len()
        );
        Ok(Self { symbol, bars })
    }

    /// Save to Parquet, preserving the original millisecond timestamp schema.
    ///
    /// Fails before creating or truncating `path` when a timestamp has
    /// sub-millisecond precision, because writing it would change the bars.
    pub fn to_parquet(&self, path: &Path) -> Result<()> {
        // Validate (and build) everything before touching the destination, so a
        // rejected write never creates or truncates `path`.
        let batch = self.to_record_batch().map_err(|error| {
            anyhow::anyhow!(
                "{error:#}. Nothing was written: {} was not created or modified, \
                 and the source data is unchanged",
                path.display()
            )
        })?;
        let properties = WriterProperties::builder()
            .set_compression(Compression::ZSTD(Default::default()))
            .build();
        let mut writer = ArrowWriter::try_new(
            std::fs::File::create(path)?,
            batch.schema(),
            Some(properties),
        )?;
        writer.write(&batch)?;
        writer.close()?;
        Ok(())
    }
}

/// Convert a bar timestamp to the Parquet writer's millisecond unit without losing precision.
fn millisecond_timestamp(timestamp: DateTime<Utc>, position: usize) -> Result<i64> {
    let nanos = timestamp.timestamp_subsec_nanos();
    // Chrono represents a leap second as nanos in 1_000_000_000..2_000_000_000, so the
    // upper bound is needed to reject leap seconds; do not drop it as redundant.
    // Pre-1970 instants are safe: `timestamp_subsec_nanos` is never negative and
    // `timestamp_millis` floors toward negative infinity, so whole-millisecond
    // values map exactly (see the pre-1970 round-trip and rejection tests).
    ensure!(
        nanos < 1_000_000_000 && nanos.is_multiple_of(1_000_000),
        "Bar {position}: timestamp {} cannot be written to Parquet without changing it; \
         the dataset writer stores whole milliseconds",
        timestamp.to_rfc3339_opts(SecondsFormat::Nanos, true)
    );
    Ok(timestamp.timestamp_millis())
}

fn checked_parquet_row_count(count: i64) -> Result<usize> {
    let count = usize::try_from(count).context("Invalid Parquet row count")?;
    ensure!(
        count <= MAX_PARQUET_ROWS,
        "Parquet row count {count} exceeds limit {MAX_PARQUET_ROWS}"
    );
    Ok(count)
}

fn required_column_indices<'a>(
    fields: impl Iterator<Item = &'a str> + Clone,
) -> Result<Vec<usize>> {
    OHLCV_COLUMNS
        .into_iter()
        .map(|name| {
            let mut matching = fields
                .clone()
                .enumerate()
                .filter(|(_, field)| *field == name);
            let (index, _) = matching
                .next()
                .with_context(|| format!("Missing {name} column"))?;
            ensure!(matching.next().is_none(), "Duplicate {name} column");
            Ok(index)
        })
        .collect()
}

fn append_batch(batch: &RecordBatch, bars: &mut Vec<Bar>) -> Result<()> {
    let get = |name| {
        batch
            .column_by_name(name)
            .with_context(|| format!("Missing {name} column"))
    };
    let timestamp = normalize_timestamp(get("timestamp")?)?;
    let timestamp_reader = timestamp_reader(&timestamp)?;
    let offset = bars.len();
    let names = &OHLCV_COLUMNS[1..];
    let numbers = names
        .iter()
        .map(|&name| numeric_column(get(name)?, name, offset))
        .collect::<Result<Vec<_>>>()?;
    bars.reserve(batch.num_rows());
    for i in 0..batch.num_rows() {
        let position = offset + i + 1;
        let number = |column: usize| -> Result<f64> {
            let array = &numbers[column];
            ensure!(
                !array.is_null(i),
                "Bar {position}: missing {}",
                names[column]
            );
            Ok(array.value(i))
        };
        bars.push(Bar {
            timestamp: timestamp_reader(i)
                .with_context(|| format!("Bar {position}: invalid timestamp"))?,
            open: number(0)?,
            high: number(1)?,
            low: number(2)?,
            close: number(3)?,
            volume: number(4)?,
        });
    }
    Ok(())
}

fn numeric_string(value: &str, position: usize, name: &str) -> Result<f64> {
    let value = value.trim();
    if let Ok(integer) = value.parse::<i64>() {
        return Ok(integer as f64);
    }
    value
        .parse::<f64>()
        .with_context(|| format!("Bar {position}: {name} must be numeric"))
}

fn numeric_column(column: &ArrayRef, name: &str, offset: usize) -> Result<Float64Array> {
    match column.data_type() {
        DataType::Dictionary(_, values) => numeric_column(&cast(column, values)?, name, offset),
        DataType::Utf8 | DataType::LargeUtf8 | DataType::Utf8View => {
            let data = cast(column, &DataType::Utf8)?;
            let strings = data.as_string::<i32>();
            let values = strings
                .iter()
                .enumerate()
                .map(|(i, value)| {
                    value
                        .filter(|text| !text.trim().is_empty())
                        .map(|s| numeric_string(s, offset + i + 1, name))
                        .transpose()
                })
                .collect::<Result<Vec<_>>>()?;
            Ok(Float64Array::from(values))
        }
        dtype if dtype.is_numeric() => {
            let data = cast(column, &DataType::Float64)?;
            Ok(data.as_primitive::<Float64Type>().clone())
        }
        _ => bail!("{name} must be numeric"),
    }
}

fn normalize_timestamp(column: &ArrayRef) -> Result<ArrayRef> {
    match column.data_type() {
        DataType::Dictionary(_, values) => normalize_timestamp(&cast(column, values)?),
        DataType::LargeUtf8 | DataType::Utf8View => Ok(cast(column, &DataType::Utf8)?),
        _ => Ok(Arc::clone(column)),
    }
}

fn timestamp_reader(column: &ArrayRef) -> Result<impl Fn(usize) -> Result<DateTime<Utc>> + '_> {
    // The enum stores the already downcast array once per batch.
    enum Timestamps<'a> {
        Seconds(&'a TimestampSecondArray),
        Millis(&'a TimestampMillisecondArray),
        Micros(&'a TimestampMicrosecondArray),
        Nanos(&'a TimestampNanosecondArray),
        Text(&'a StringArray),
    }
    macro_rules! typed {
        ($type:ty) => {
            column
                .as_any()
                .downcast_ref::<$type>()
                .context("unexpected timestamp array")?
        };
    }
    let timestamps = match column.data_type() {
        DataType::Timestamp(TimeUnit::Second, _) => {
            Timestamps::Seconds(typed!(TimestampSecondArray))
        }
        DataType::Timestamp(TimeUnit::Millisecond, _) => {
            Timestamps::Millis(typed!(TimestampMillisecondArray))
        }
        DataType::Timestamp(TimeUnit::Microsecond, _) => {
            Timestamps::Micros(typed!(TimestampMicrosecondArray))
        }
        DataType::Timestamp(TimeUnit::Nanosecond, _) => {
            Timestamps::Nanos(typed!(TimestampNanosecondArray))
        }
        DataType::Utf8 => Timestamps::Text(typed!(StringArray)),
        _ => bail!("expected a datetime column or ISO 8601 datetime strings"),
    };
    Ok(move |index| {
        ensure!(!column.is_null(index), "missing value");
        match timestamps {
            Timestamps::Seconds(array) => DateTime::from_timestamp(array.value(index), 0),
            Timestamps::Millis(array) => DateTime::from_timestamp_millis(array.value(index)),
            Timestamps::Micros(array) => DateTime::from_timestamp_micros(array.value(index)),
            Timestamps::Nanos(array) => Some(DateTime::from_timestamp_nanos(array.value(index))),
            Timestamps::Text(array) => return parse_timestamp_text(array.value(index)),
        }
        .context("timestamp is out of range")
    })
}

pub(crate) fn parse_timestamp_text(value: &str) -> Result<DateTime<Utc>> {
    let value = value.trim();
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

    fn temp_file(name: &str) -> std::path::PathBuf {
        let base = std::env::temp_dir();
        let unique = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        base.join(format!(
            "qbt-dataset-{}-{unique}-{name}",
            std::process::id()
        ))
    }

    fn load_csv(contents: &str) -> Result<PriceSeries> {
        let path = temp_file("input.csv");
        std::fs::write(&path, contents)?;
        let result = PriceSeries::from_csv(&path, "TEST".into());
        std::fs::remove_file(path)?;
        result
    }

    #[test]
    fn csv_header_timestamps_and_field_diagnostics() -> Result<()> {
        let header = "timestamp,open,high,low,close,volume";
        let csv = format!(
            "\u{feff}{header}\n2020-01-01 00:00:00,10,10,10,10,1\n2020-01-01T01:00,10,10,10,10,1\n"
        );
        let series = load_csv(&csv)?;
        series.validate()?;
        assert_eq!(series.bars[0].timestamp.timestamp(), 1_577_836_800);
        for (row, error) in [
            ("2020-01-01T00:00Z,10,10,10,,1", "Bar 1: missing close"),
            ("2020-01-01T00:00Z,10,10,10,10", "Bar 1: missing volume"),
            (
                "2020-01-01T00:00Z,10,10,10,10,1,2",
                "Bar 1: expected at most 6 fields, found 7",
            ),
            ("2020-01-01T00:00Z,10,10,10,  ,1", "Bar 1: missing close"),
            (
                "2020-01-01T00:00Z,banana,10,10,10,1",
                "Bar 1: open must be numeric",
            ),
        ] {
            assert_eq!(
                load_csv(&format!("{header}\n{row}\n"))
                    .unwrap_err()
                    .to_string(),
                error
            );
        }
        assert_eq!(
            load_csv("timestamp,open,high,low,close\n")
                .unwrap_err()
                .to_string(),
            "Missing volume column"
        );
        assert_eq!(
            load_csv(&format!("{header},open\n"))
                .unwrap_err()
                .to_string(),
            "Duplicate open column"
        );
        Ok(())
    }

    #[test]
    fn parquet_projects_ohlcv_and_preserves_a_round_trip() -> Result<()> {
        use arrow_array::{BooleanArray, Float32Array, Int64Array};
        let path = temp_file("roundtrip.parquet");
        let sample = series_with_timestamps(&[0, 3600]);
        sample.to_parquet(&path)?;
        let loaded = PriceSeries::from_parquet(&path, "TEST".into());
        std::fs::remove_file(&path)?;
        let loaded = loaded?;
        assert_eq!(
            serde_json::to_value(&loaded.bars)?,
            serde_json::to_value(&sample.bars)?
        );

        let path = temp_file("projected.parquet");
        let arrays: [ArrayRef; 7] = [
            Arc::new(BooleanArray::from(vec![true, false])),
            Arc::new(TimestampMillisecondArray::from(vec![0, 3_600_000]).with_timezone("UTC")),
            Arc::new(Int64Array::from(vec![10, 11])),
            Arc::new(Float32Array::from(vec![10.0, 11.0])),
            Arc::new(Float32Array::from(vec![10.0, 11.0])),
            Arc::new(Int64Array::from(vec![10, 11])),
            Arc::new(Float64Array::from(vec![0.0, 1.0])),
        ];
        let batch =
            RecordBatch::try_from_iter(["extra"].into_iter().chain(OHLCV_COLUMNS).zip(arrays))?;
        let mut writer = ArrowWriter::try_new(std::fs::File::create(&path)?, batch.schema(), None)?;
        writer.write(&batch)?;
        writer.close()?;
        let loaded = PriceSeries::from_parquet(&path, "TEST".into());
        std::fs::remove_file(&path)?;
        let loaded = loaded?;
        loaded.validate()?;
        assert_eq!(loaded.bars[1].open, 11.0);
        Ok(())
    }

    #[test]
    fn parquet_writer_uses_legacy_column_orders() -> Result<()> {
        use parquet::basic::ColumnOrder;

        let path = temp_file("legacy-column-orders.parquet");
        series_with_timestamps(&[0, 3600]).to_parquet(&path)?;
        let column_orders = ParquetRecordBatchReaderBuilder::try_new(std::fs::File::open(&path)?)
            .map(|reader| reader.metadata().file_metadata().column_orders().cloned());
        std::fs::remove_file(&path)?;
        let column_orders = column_orders?.context("missing column orders")?;
        assert_eq!(column_orders.len(), OHLCV_COLUMNS.len());
        assert!(
            column_orders
                .iter()
                .all(|order| matches!(order, ColumnOrder::TYPE_DEFINED_ORDER(_)))
        );
        Ok(())
    }

    /// Two hourly bars starting `base` seconds from the epoch, with `nanos` as each
    /// bar's sub-second part (a negative `base` gives pre-1970 bars).
    fn series_with_offsets(base: i64, nanos: &[u32]) -> PriceSeries {
        let mut series = series_with_timestamps(&[base, base + 3600]);
        for (bar, &nanos) in series.bars.iter_mut().zip(nanos) {
            bar.timestamp = DateTime::from_timestamp(bar.timestamp.timestamp(), nanos).unwrap();
        }
        series
    }

    #[test]
    fn parquet_round_trips_millisecond_timestamps_byte_for_byte() -> Result<()> {
        for (base, nanos, first_millis) in [
            (0, [0, 0], 0),
            (0, [123_000_000, 999_000_000], 123),
            // Pre-1970: -1 s + 999 ms is -1 ms; `timestamp_subsec_nanos` stays
            // non-negative while `timestamp_millis` floors toward negative infinity.
            (-1, [999_000_000, 999_000_000], -1),
            (-7200, [0, 1_000_000], -7_200_000),
        ] {
            let sample = series_with_offsets(base, &nanos);
            assert_eq!(sample.bars[0].timestamp.timestamp_millis(), first_millis);
            let first = temp_file("aligned-first.parquet");
            let second = temp_file("aligned-second.parquet");
            let result = (|| {
                sample.to_parquet(&first)?;
                let loaded = PriceSeries::from_parquet(&first, "TEST".into())?;
                loaded.to_parquet(&second)?;
                Ok::<_, anyhow::Error>((loaded, std::fs::read(&first)?, std::fs::read(&second)?))
            })();
            let _ = std::fs::remove_file(&first);
            let _ = std::fs::remove_file(&second);
            let (loaded, first_bytes, second_bytes) = result?;
            assert_eq!(loaded.bars.len(), sample.bars.len());
            for (loaded, original) in loaded.bars.iter().zip(&sample.bars) {
                assert_eq!(loaded.timestamp, original.timestamp);
                assert_eq!(
                    loaded.timestamp.timestamp_subsec_nanos(),
                    original.timestamp.timestamp_subsec_nanos()
                );
            }
            assert_eq!(loaded.bars[0].timestamp.timestamp_millis(), first_millis);
            assert_eq!(first_bytes, second_bytes, "{base} {nanos:?}");
        }
        Ok(())
    }

    #[test]
    fn parquet_writer_rejects_sub_millisecond_timestamps_without_touching_output() -> Result<()> {
        for (base, nanos, position) in [
            (0, [0, 1_000], 2),
            (0, [0, 1], 2),
            (0, [0, 123_456_789], 2),
            (0, [500_000, 0], 1),
            // Pre-1970: -1 s + 999.5 ms is -0.5 ms, and must be rejected rather
            // than floored to -1 ms.
            (-1, [999_500_000, 999_000_000], 1),
            (-7200, [0, 999_999_999], 2),
        ] {
            let sample = series_with_offsets(base, &nanos);
            let text = sample.bars[position - 1]
                .timestamp
                .to_rfc3339_opts(SecondsFormat::Nanos, true);
            let expected = format!(
                "Bar {position}: timestamp {text} cannot be written to Parquet without changing it; \
                 the dataset writer stores whole milliseconds"
            );
            assert_eq!(sample.to_record_batch().unwrap_err().to_string(), expected);
            let untouched = |path: &Path| {
                format!(
                    "{expected}. Nothing was written: {} was not created or modified, \
                     and the source data is unchanged",
                    path.display()
                )
            };

            let missing = temp_file("fractional-missing.parquet");
            assert_eq!(
                sample.to_parquet(&missing).unwrap_err().to_string(),
                untouched(&missing)
            );
            assert!(!missing.exists(), "a rejected write must not create output");

            let existing = temp_file("fractional-existing.parquet");
            std::fs::write(&existing, b"original bytes")?;
            let error = sample.to_parquet(&existing).unwrap_err().to_string();
            let bytes = std::fs::read(&existing);
            std::fs::remove_file(&existing)?;
            assert_eq!(error, untouched(&existing));
            assert_eq!(bytes?, b"original bytes");
        }

        let leap = DateTime::from_timestamp(3599, 1_000_000_000).unwrap();
        assert!(millisecond_timestamp(leap, 1).is_err());
        Ok(())
    }

    #[test]
    fn parquet_reader_keeps_sub_millisecond_input() -> Result<()> {
        let path = temp_file("fractional-input.parquet");
        let micros = TimestampMicrosecondArray::from(vec![0, 3_600_000_001]);
        let mut columns = series_with_timestamps(&[0, 3600])
            .to_record_batch()?
            .columns()
            .to_vec();
        columns[0] = Arc::new(micros);
        let batch = RecordBatch::try_from_iter(OHLCV_COLUMNS.into_iter().zip(columns))?;
        let mut writer = ArrowWriter::try_new(std::fs::File::create(&path)?, batch.schema(), None)?;
        writer.write(&batch)?;
        writer.close()?;
        let original = std::fs::read(&path)?;
        let loaded = PriceSeries::from_parquet(&path, "TEST".into());
        let unchanged = std::fs::read(&path);
        std::fs::remove_file(&path)?;
        let loaded = loaded?;
        assert_eq!(unchanged?, original);
        assert_eq!(loaded.bars[1].timestamp.timestamp_subsec_nanos(), 1_000);
        assert!(loaded.to_record_batch().is_err());
        Ok(())
    }

    #[test]
    fn parquet_null_and_schema_checks() -> Result<()> {
        let a = series_with_timestamps(&[0, 3600]).to_record_batch()?;
        let mut columns = a.columns().to_vec();
        columns[4] = Arc::new(Float64Array::from(vec![Some(100.0), None]));
        let batch = RecordBatch::try_from_iter(OHLCV_COLUMNS.into_iter().zip(columns))?;
        let mut bars = Vec::new();
        assert_eq!(
            append_batch(&batch, &mut bars).unwrap_err().to_string(),
            "Bar 2: missing close"
        );
        assert_eq!(
            required_column_indices(OHLCV_COLUMNS.into_iter().chain(["open"]))
                .unwrap_err()
                .to_string(),
            "Duplicate open column"
        );
        assert!(checked_parquet_row_count(-1).is_err());
        assert_eq!(
            checked_parquet_row_count(MAX_PARQUET_ROWS as i64)?,
            MAX_PARQUET_ROWS
        );
        assert!(checked_parquet_row_count(MAX_PARQUET_ROWS as i64 + 1).is_err());
        Ok(())
    }

    #[test]
    fn parquet_timestamp_arrays_are_read_as_utc() -> Result<()> {
        use arrow_array::builder::StringDictionaryBuilder;
        use arrow_array::types::Int8Type;
        let mut dictionary = StringDictionaryBuilder::<Int8Type>::new();
        dictionary.append("2020-01-01 00:00:00")?;
        let seconds = 1_577_836_800_i64;
        let arrays: [ArrayRef; 10] = [
            Arc::new(TimestampSecondArray::from(vec![seconds])),
            Arc::new(TimestampSecondArray::from(vec![seconds]).with_timezone("UTC")),
            Arc::new(TimestampMillisecondArray::from(vec![seconds * 1_000])),
            Arc::new(TimestampMillisecondArray::from(vec![seconds * 1_000]).with_timezone("UTC")),
            Arc::new(TimestampMicrosecondArray::from(vec![seconds * 1_000_000])),
            Arc::new(
                TimestampMicrosecondArray::from(vec![seconds * 1_000_000]).with_timezone("UTC"),
            ),
            Arc::new(TimestampNanosecondArray::from(vec![
                seconds * 1_000_000_000,
            ])),
            Arc::new(
                TimestampNanosecondArray::from(vec![seconds * 1_000_000_000]).with_timezone("UTC"),
            ),
            Arc::new(StringArray::from(vec!["2020-01-01T01:00:00+01:00"])),
            Arc::new(dictionary.finish()),
        ];
        for array in arrays {
            let normalized = normalize_timestamp(&array)?;
            assert_eq!(timestamp_reader(&normalized)?(0)?.timestamp(), seconds);
        }
        Ok(())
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
