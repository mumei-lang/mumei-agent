atom arith_left_assoc(x: i64, y: i64) -> i64
requires: x >= y => x != y;
ensures: result != x;
body: { x - y - 1 };
