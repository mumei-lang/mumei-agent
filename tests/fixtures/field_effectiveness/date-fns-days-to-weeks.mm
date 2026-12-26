atom days_to_weeks(days: i64) -> i64
    requires: true;
    ensures: 7 * result <= days && days < 7 * result + 7;
    body: {
        if days < 0 && days % 7 != 0 {
            days / 7 - 1
        } else {
            days / 7
        }
    };
