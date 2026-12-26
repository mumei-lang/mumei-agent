atom div32_overflow(hi: i64, y: i64) -> i64
    requires: hi >= 0 && hi <= 4294967295 && y >= 0 && y <= 4294967295;
    ensures: (hi >= y => result == 1) && (hi < y => result == 0) && result >= 0 && result <= 1;
    body: {
        if hi >= y { 1 } else { 0 }
    };
