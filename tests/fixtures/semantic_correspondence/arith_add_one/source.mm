atom arith_add_one(x: i64) -> i64
requires: true;
ensures: result != x;
body: { x + 1 };
