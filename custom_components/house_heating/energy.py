"""Radiator decisions and bounded, restart-safe telemetry. All times are UTC seconds."""
from statistics import median

DAY = 86400
DWELL = 900


def single_replacement(previous, current):
    """Preserve activation only for a one-for-one replacement in the same room."""
    if not previous or not current:
        return False
    def layout(config):
        return {**config, "rooms": {
            k: {i: v for i, v in room.items() if i != "radiators"}
            for k, room in config.get("rooms", {}).items()}}
    if layout(previous) != layout(current):
        return False
    before, after = [], []
    for key, room in current["rooms"].items():
        old = previous["rooms"][key].get("radiators", [])
        new = room.get("radiators", [])
        if len(old) != len(new):
            return False
        before.extend(old)
        after.extend(new)
    return (len(after) == len(set(after)) and len(before) == len(set(before))
            and len(set(after) - set(before)) == 1)


def defer_switch(since, target, reading, request, explicit, other_path):
    """Only delay a reversal within the comfort band during an existing cycle."""
    if explicit or reading is None or not 0 <= since < DWELL:
        return False
    if request:
        return other_path and reading > target - 2
    return other_path and reading < target + 0.5


class History:
    def __init__(self, keys, data, now):
        self.rows = {k: data.get(k) or dict(start=now, modes=[], repairs=[], samples=[])
                     for k in keys}

    def event(self, key, kind, now):
        row = self.rows[key]
        row[kind] = [t for t in row[kind] if now - 7 * DAY < t <= now][-4095:] + [now]

    def sample(self, key, value, now):
        row = self.rows[key]
        points = row["samples"]
        if value is None or not 0 <= value <= 100:
            return False
        if points and 0 <= now - points[-1][0] < 3600:
            return False
        # A large step upwards is likely a new set of cells.
        if points and value >= points[-1][1] + 20:
            points = []
            row.pop("alert", None)
        row["samples"] = [[t, v] for t, v in points if now - 32 * DAY < t < now]
        row["samples"].append([now, value])
        return True

    def summary(self, key, now):
        row = self.rows[key]
        samples = row["samples"]

        def count(kind, days):
            return sum(now - days * DAY < t <= now for t in row[kind])

        def level(days):
            end = now - days * DAY
            values = [v for t, v in samples if end - 21600 < t <= end]
            return median(values) if len(values) >= 3 else None

        current = level(0)

        def drop(days):
            old = level(days)
            if old is not None and current is not None:
                return round(old - current, 1)
            return None

        week, month = drop(7), drop(30)
        days = None
        if month is not None and month >= 2 and len(samples) >= 360:
            days = round(current * 30 / month)
        return dict(since=row["start"], switches_day=count("modes", 1),
                    switches_week=count("modes", 7), recoveries_day=count("repairs", 1),
                    recoveries_week=count("repairs", 7), drop_week=week,
                    drop_month=month, estimated_days=days)
