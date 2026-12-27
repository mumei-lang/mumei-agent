pub fn divide(a: u64, b: u64) -> u64 {
    a.checked_div(b).unwrap_or(0)
}
