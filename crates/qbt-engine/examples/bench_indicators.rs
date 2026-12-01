use anyhow::{Context, Result};
use qbt_engine::data::PriceSeries;
use qbt_engine::strategy::{rolling_vol, sma};
use serde_json::json;
use std::hint::black_box;
use std::path::Path;
use std::time::Instant;

const FNV_OFFSET: u64 = 0xcbf2_9ce4_8422_2325;
const FNV_PRIME: u64 = 0x0000_0100_0000_01b3;

type IndicatorFn = fn(&[f64], usize) -> Vec<f64>;

fn fnv1a(values: &[f64]) -> u64 {
    values
        .iter()
        .flat_map(|value| value.to_bits().to_le_bytes())
        .fold(FNV_OFFSET, |hash, byte| {
            (hash ^ u64::from(byte)).wrapping_mul(FNV_PRIME)
        })
}

fn main() -> Result<()> {
    let args: Vec<String> = std::env::args().collect();
    let [_, csv, repeats] = args.as_slice() else {
        anyhow::bail!("usage: bench_indicators <csv> <repeats>");
    };
    let repeats: usize = repeats
        .parse()
        .context("repeats must be a positive integer")?;
    anyhow::ensure!(repeats > 0, "repeats must be positive");

    let series = PriceSeries::from_path(Path::new(csv), "DATA".to_string())?;
    let closes = series.closes();
    let indicators: [(&str, IndicatorFn, usize); 3] = [
        ("sma_20", sma, 20),
        ("sma_200", sma, 200),
        ("rolling_vol_30", rolling_vol, 30),
    ];

    for (name, function, window) in indicators {
        let mut seconds = Vec::with_capacity(repeats);
        let mut checksum = 0;
        for _ in 0..repeats {
            let started = Instant::now();
            let output = function(black_box(&closes), black_box(window));
            seconds.push(started.elapsed().as_secs_f64());
            checksum = fnv1a(&output);
            black_box(output);
        }
        println!(
            "{}",
            json!({
                "indicator": name,
                "bars": closes.len(),
                "seconds": seconds,
                "checksum": format!("{checksum:016x}"),
            })
        );
    }
    Ok(())
}
