atom arith_div_requires(x: i64, y: i64) -> i64
requires: y != 0;
ensures: x == 0 => result == 0;
body: { x / y };
