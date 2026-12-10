from __future__ import annotations

import json
from datetime import datetime, timedelta


def format_countdown(seconds: int) -> str:
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def group_timers(
    entries: list[dict], threshold_seconds: float
) -> list[list[dict]]:
    ordered = sorted(entries, key=lambda item: item["seconds"])
    clusters: list[list[dict]] = []
    for entry in ordered:
        if (
            clusters
            and entry["seconds"] - clusters[-1][0]["seconds"]
            <= threshold_seconds
        ):
            clusters[-1].append(entry)
        else:
            clusters.append([entry])
    return clusters


def compute_schedule(
    captured_at: datetime,
    timers: dict[str, dict],
    buffer_seconds: int = 60,
    lead_seconds: float = 0,
    group_threshold_minutes: float = 3,
) -> list[dict]:
    entries = [
        {"station": station, "seconds": data["seconds"]}
        for station, data in timers.items()
    ]
    if not entries:
        return []
    clusters = group_timers(
        entries, max(0.0, float(group_threshold_minutes)) * 60
    )
    earliest = captured_at + timedelta(seconds=10)
    points: list[dict] = []
    for cluster in clusters:
        anchor = min(cluster, key=lambda item: item["seconds"])
        fire_at = captured_at + timedelta(
            seconds=anchor["seconds"] + buffer_seconds - lead_seconds
        )
        if fire_at < earliest:
            fire_at = earliest
        points.append(
            {
                "at": fire_at.isoformat(timespec="seconds"),
                "anchor": anchor["station"],
                "countdown": format_countdown(anchor["seconds"]),
                "stations": [item["station"] for item in cluster],
            }
        )
    points.sort(key=lambda point: point["at"])
    return points


def self_test() -> None:
    captured = datetime.fromisoformat("2026-11-01T14:15:21")
    timers = {
        "技术中心": {"seconds": 3 * 3600 + 1 * 60 + 57},
        "工作台": {"seconds": 5 * 3600 + 1 * 60 + 41},
        "制药台": {"seconds": 5 * 3600 + 1 * 60 + 52},
        "防具台": {"seconds": 5 * 3600 + 1 * 60 + 46},
    }
    points = compute_schedule(captured, timers)
    print(json.dumps(points, ensure_ascii=False, indent=2))
    assert len(points) == 2, points
    assert points[0]["at"] == "2026-11-01T17:18:18", points[0]
    assert points[0]["anchor"] == "技术中心", points[0]
    assert points[0]["stations"] == ["技术中心"], points[0]
    assert points[1]["at"] == "2026-11-01T19:18:02", points[1]
    assert points[1]["anchor"] == "工作台", points[1]
    assert set(points[1]["stations"]) == {"工作台", "制药台", "防具台"}

    points = compute_schedule(
        captured, timers, buffer_seconds=60, lead_seconds=60
    )
    assert points[0]["at"] == "2026-11-01T17:17:18", points[0]
    assert points[1]["at"] == "2026-11-01T19:17:02", points[1]

    points = compute_schedule(
        captured,
        {"技术中心": {"seconds": 30}},
        buffer_seconds=60,
        lead_seconds=300,
    )
    assert points[0]["at"] == "2026-11-01T14:15:31", points[0]
    assert compute_schedule(captured, {}) == []


if __name__ == "__main__":
    self_test()
    print("planner self-test passed")
