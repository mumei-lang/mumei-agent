atom fee_within_cap(fee: i64, cap: i64) -> bool
  requires: fee >= 0 && cap >= 0;
  ensures: result == (fee <= cap);
  effects: [];
  body: fee < cap;
