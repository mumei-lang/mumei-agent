def _ymd2ord(year, month, day):
    y = year - 1
    days_before_year = y * 365 + y // 4 - y // 100 + y // 400
    days_before_month = (-1, 0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    leap = year % 4 == 0 and (year % 100 != 0 or year % 400 == 0)
    return days_before_year - 719162 + days_before_month[month] + (month >= 2 and leap) + day - 1
