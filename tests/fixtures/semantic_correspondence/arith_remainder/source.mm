atom arith_remainder(x: i64, y: i64) -> i64
requires: y > 0;
ensures: result < y;
body: { x % y };
