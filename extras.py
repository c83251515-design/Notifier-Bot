"""Summaries, goals, warnings and the chart. Pure functions, no Discord or game needed."""
import re
import struct
import zlib

NOT_CURRENCY = ("Pets", "Slots", "Hatched", "Game", "Egg left")


def parse(content: str) -> dict[str, int]:
    return {name: int(value.replace(",", ""))
            for name, value in re.findall(r"^([^:\n]+): ([\d,]+)$", content, re.M)}


def huges(values: dict[str, int]) -> dict[str, int]:
    return {n: v for n, v in values.items() if "Huge" in n}


def currencies(values: dict[str, int]) -> dict[str, int]:
    return {n: v for n, v in values.items() if "Huge" not in n and n not in NOT_CURRENCY}


def report(old: dict[str, int], new: dict[str, int]) -> str:
    lines = []
    if "Hatched" in new and "Hatched" in old:
        # the counter restarts when the hatch script is run again
        gained = new["Hatched"] - old["Hatched"]
        lines.append(f"Eggs hatched: {gained if gained >= 0 else new['Hatched']:,}")
    for name, value in huges(new).items():
        if value > old.get(name, 0):
            lines.append(f"🎉 {name} +{value - old.get(name, 0)}")
    before, after = currencies(old), currencies(new)
    for name in sorted(before.keys() | after.keys()):
        change = after.get(name, 0) - before.get(name, 0)
        if change:
            lines.append(f"{name}: {change:+,}")
    return "\n".join(lines) or "No change."


def parse_amount(text: str) -> int | None:
    match = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([kmbt]?)\s*", text.lower().replace(",", ""))
    if not match:
        return None
    return int(float(match[1]) * {"": 1, "k": 1e3, "m": 1e6, "b": 1e9, "t": 1e12}[match[2]])


def low_inventory(values: dict[str, int]) -> bool:
    slots = values.get("Slots", 0)
    return slots > 0 and slots * 0.9 <= values.get("Pets", 0) < slots


def activity(values: dict[str, int]) -> tuple:
    """What must keep changing while an account is farming."""
    return values.get("Pets"), values.get("Hatched")


def per_hour(history: list, currency: str, since: float) -> float | None:
    points = [(t, v.get(currency, 0)) for t, v in history if t >= since]
    if len(points) < 2 or points[-1][0] <= points[0][0]:
        return None
    return (points[-1][1] - points[0][1]) * 3600 / (points[-1][0] - points[0][0])


def in_quiet(hour: int, start: int, end: int) -> bool:
    """Whether hour is inside start..end, which may run past midnight."""
    return start <= hour < end if start <= end else hour >= start or hour < end


def add_today(today: dict, date: str, old: dict[str, int], new: dict[str, int]) -> dict:
    """Adds what changed between two readings to the day's counters."""
    if today.get("date") != date:
        today = {"date": date, "eggs": 0, "huges": 0}
    if "Hatched" in new and "Hatched" in old:
        gained = new["Hatched"] - old["Hatched"]
        today["eggs"] += gained if gained >= 0 else new["Hatched"]
    if old:
        today["huges"] += sum(max(0, v - old.get(n, 0)) for n, v in huges(new).items())
    return today


def luck(counts: list[int]) -> str:
    return (f"{len(counts)} huges, {sum(counts) // len(counts):,} eggs each on average. "
            f"Luckiest {min(counts):,}, unluckiest {max(counts):,}.")


def chart(points: list[tuple[float, int]], width: int = 800, height: int = 300) -> bytes:
    """A line chart as PNG bytes. points are (time, value), oldest first."""
    pixels = [bytearray(b"\x2b\x2d\x31" * width) for _ in range(height)]
    start, end = points[0][0], points[-1][0]
    low, high = min(v for _, v in points), max(v for _, v in points)

    def place(point):
        x = 10 + (point[0] - start) / ((end - start) or 1) * (width - 21)
        y = height - 11 - (point[1] - low) / ((high - low) or 1) * (height - 21)
        return x, y

    for (x0, y0), (x1, y1) in zip(map(place, points), map(place, points[1:])):
        steps = int(max(abs(x1 - x0), abs(y1 - y0))) + 1
        for i in range(steps + 1):
            x, y = round(x0 + (x1 - x0) * i / steps), round(y0 + (y1 - y0) * i / steps)
            for dy in (-1, 0, 1):
                pixels[y + dy][x * 3:x * 3 + 3] = b"\x57\xf2\x87"

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))

    raw = b"".join(b"\x00" + bytes(row) for row in pixels)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))
