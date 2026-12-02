pub struct SplitMix64(u64);

impl SplitMix64 {
    pub fn new(seed: u64) -> Self {
        Self(seed)
    }

    pub fn next_u64(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E3779B97F4A7C15);
        let mut value = self.0;
        value = (value ^ (value >> 30)).wrapping_mul(0xBF58476D1CE4E5B9);
        value = (value ^ (value >> 27)).wrapping_mul(0x94D049BB133111EB);
        value ^ (value >> 31)
    }

    pub fn next_below(&mut self, n: u64) -> u64 {
        assert!(n > 0, "upper bound must be greater than zero");
        self.next_u64() % n
    }
}

#[cfg(test)]
mod tests {
    use super::SplitMix64;

    #[test]
    fn splitmix64_matches_reference_vector() {
        assert_eq!(SplitMix64::new(0).next_u64(), 0xE220A8397B1DCDAF);
    }

    #[test]
    #[should_panic(expected = "upper bound must be greater than zero")]
    fn next_below_rejects_zero() {
        SplitMix64::new(0).next_below(0);
    }
}
