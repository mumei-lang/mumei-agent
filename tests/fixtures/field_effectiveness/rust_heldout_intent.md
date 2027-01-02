# Held-out Rust scalar fixtures

These are synthetic cases held out of the original pilot, not historical defects
or outputs from a live model. The candidate files stand in for weak generation.
The pairs project pure Rust `i64` comparisons into Mumei scalar expressions;
the gate does not check that correspondence.

## Withdrawal policy

For a nonnegative balance, approve a withdrawal exactly when it is positive
and does not exceed the available balance. A positive withdrawal of the full
balance must be approved.

```rust
fn checked_withdraw_guard_buggy(balance: i64, amount: i64) -> bool {
    amount > 0 && amount < balance
}

fn checked_withdraw_guard(balance: i64, amount: i64) -> bool {
    amount > 0 && amount <= balance
}
```

## Paging pair

No reviewed clause is supplied for this pair.

```rust
fn page_offset_in_bounds_buggy(offset: i64, len: i64) -> bool {
    offset >= 0 && offset <= len
}

fn page_offset_in_bounds(offset: i64, len: i64) -> bool {
    offset >= 0 && offset < len
}
```
