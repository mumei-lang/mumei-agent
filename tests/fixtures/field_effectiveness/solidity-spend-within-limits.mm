atom spend_within_limits(amount: i64, balance: i64, allowance: i64) -> bool
  requires: amount >= 0 && balance >= 0 && allowance >= 0;
  ensures: result == (amount <= balance && amount <= allowance);
  effects: [];
  body: amount <= balance;
