"""The weekly schedule as the thermostat stores it (PROTOCOL.md 5.2), for the schedule card.

A day is a list of periods, each {"temp": °C, "until": "HH:MM"}, the last one until "24:00". On the
wire a day is always seven (temp×2, minutes÷10) pairs: the last period repeats to fill them.
Day 0 is Saturday. A write takes a day group (7 weekend, 8 weekdays, 9 all); a read does not, so a
week is seven reads.
"""
from __future__ import annotations

SCHEDULE_WRITE, SCHEDULE_READ, SCHEDULE_REPLY = 0x10, 0x20, 0x21
DAYS = {"sat": 0, "sun": 1, "mon": 2, "tue": 3, "wed": 4, "thu": 5, "fri": 6}
WEEKEND, WEEKDAYS = ("sat", "sun"), ("mon", "tue", "wed", "thu", "fri")
GROUP_WEEKEND, GROUP_WEEKDAYS, GROUP_ALL = 7, 8, 9
GROUP_DAYS = {GROUP_WEEKEND: [0, 1], GROUP_WEEKDAYS: [2, 3, 4, 5, 6], GROUP_ALL: list(range(7))}
SLOTS = 7
END = 144  # 24:00 in ten-minute steps


def _hhmm(steps: int) -> str:
    return f"{steps * 10 // 60:02d}:{steps * 10 % 60:02d}"


def _steps(hhmm: str) -> int:
    h, m = (int(x) for x in hhmm.split(":"))
    return (h * 60 + m) // 10


def is_day_reply(data: bytes, day: int) -> bool:
    return len(data) >= 2 + 2 * SLOTS and data[0] == SCHEDULE_REPLY and data[1] == day


def is_write_ack(data: bytes) -> bool:
    return len(data) >= 2 and data[0] == 0x02 and data[1] == 0x02


def decode_day(data: bytes) -> list[dict]:
    """The periods of a `21 <day> <pairs>` answer, settled into a day that can be written back.

    The thermostat checks nothing, so a stored day can hold times that go back, or temperatures out
    of range (a day written with too few pairs keeps buffer junk). As in the web app, the day ends at
    the first time that does not move forward, and that period runs to 24:00; a pair whose
    temperature is out of range ends it at the period before.
    """
    periods, last = [], 0
    for i in range(SLOTS):
        temp, until = data[2 + 2 * i] / 2, data[3 + 2 * i]
        if periods and not 4.5 <= temp <= 30:  # junk: the period before runs to the end of the day
            periods[-1]["until"] = "24:00"
            break
        temp = min(30.0, max(4.5, temp))
        if until >= END or until <= last or i == SLOTS - 1:
            periods.append({"temp": temp, "until": "24:00"})
            break
        periods.append({"temp": temp, "until": _hhmm(until)})
        last = until
    return periods


def encode_day(day: int, periods: list[dict]) -> bytes:
    pairs = [(round(p["temp"] * 2), END if p["until"] == "24:00" else _steps(p["until"])) for p in periods]
    pairs += [pairs[-1]] * (SLOTS - len(pairs))
    return bytes([SCHEDULE_WRITE, day, *(b for pair in pairs for b in pair)])


def validate_day(periods: list[dict]) -> None:
    """Raise ValueError unless the thermostat can store the day as it is: it checks nothing itself."""
    if not 1 <= len(periods) <= SLOTS:
        raise ValueError(f"a day has 1 to {SLOTS} periods")
    last = 0
    for i, p in enumerate(periods):
        temp, until = p["temp"], p["until"]
        if not (4.5 <= temp <= 30 and temp * 2 == int(temp * 2)):
            raise ValueError(f"{temp} °C: a temperature is 4.5 to 30 °C, in steps of 0.5")
        end = END if until == "24:00" else _steps(until)
        if until != "24:00" and (_hhmm(end) != until or end <= last or end >= END):
            raise ValueError(f"{until}: the times go up, on the 10-minute grid, before 24:00")
        if (i == len(periods) - 1) != (end == END):
            raise ValueError("the last period, and only it, runs until 24:00")
        last = end


def plan(week: dict[str, list[dict]]) -> list[tuple[int, list[dict]]]:
    """The fewest writes for a week: one when all days match, a group for the weekend or weekdays."""
    same = lambda names: all(week[n] == week[names[0]] for n in names)  # noqa: E731
    if same(tuple(DAYS)):
        return [(GROUP_ALL, week["mon"])]
    out = []
    out += [(GROUP_WEEKEND, week["sat"])] if same(WEEKEND) else [(DAYS[n], week[n]) for n in WEEKEND]
    out += [(GROUP_WEEKDAYS, week["mon"])] if same(WEEKDAYS) else [(DAYS[n], week[n]) for n in WEEKDAYS]
    return out
