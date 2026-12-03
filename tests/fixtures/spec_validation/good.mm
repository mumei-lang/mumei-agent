atom increment(x: i64)
    requires: x >= 0;
    ensures: result == x + 1;
    body: {
        x + 1
    };
