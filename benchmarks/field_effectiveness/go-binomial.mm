atom binomial_guard(n: i64, k: i64) -> i64
    requires: k <= 0 || k > n;
    ensures: ((k < 0 || k > n) => result == 0) && ((k == 0 && n >= 0) => result == 1);
    body: {
        if k < 0 || k > n { 0 } else { 1 }
    };
