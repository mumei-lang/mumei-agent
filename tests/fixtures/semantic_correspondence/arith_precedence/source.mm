atom arith_precedence(x: i64, y: i64) -> i64
requires: true;
ensures: result == result;
body: { x + y * 2 };
