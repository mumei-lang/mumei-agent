atom arith_nested_ifs(x: i64, y: i64) -> i64
requires: true;
ensures: result <= x || true;
body: { if x > 0 { if y > x * 2 { x / y } else { x % y } } else { if x < y { 0 } else { y % x } } };
