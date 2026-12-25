atom arith_div_under_if(x: i64, y: i64) -> i64
requires: y != 0;
ensures: x <= 0 => result == 0;
body: { if x > 0 { x / y } else { 0 } };
