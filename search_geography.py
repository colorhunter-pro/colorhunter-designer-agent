"""Stable Russian search order and Natural Earth boundary for open data queries."""
import json
from pathlib import Path

BOUNDARY = Path(__file__).with_name("data") / "russia_boundary.geojson"

# Preserve indices of the first five areas: existing Overture checkpoints use them.
LEGACY = (
    (55.55, 37.30, 55.95, 37.95),
    (59.79, 30.12, 60.07, 30.56),
    (56.71, 60.42, 56.94, 60.82),
    (55.69, 48.95, 55.92, 49.31),
    (54.90, 82.79, 55.15, 83.12),
)
MILLION_CITIES = (
    ("Москва", 55.75, 37.62), ("Санкт-Петербург", 59.94, 30.31),
    ("Екатеринбург", 56.84, 60.61), ("Казань", 55.79, 49.12),
    ("Новосибирск", 55.03, 82.92), ("Красноярск", 56.02, 92.87),
    ("Нижний Новгород", 56.32, 44.00), ("Челябинск", 55.16, 61.40),
    ("Уфа", 54.74, 55.97), ("Самара", 53.20, 50.15),
    ("Ростов-на-Дону", 47.24, 39.71), ("Краснодар", 45.04, 38.98),
    ("Омск", 54.99, 73.37), ("Воронеж", 51.67, 39.20),
    ("Пермь", 58.01, 56.23), ("Волгоград", 48.71, 44.51),
)
SMALLER_CITIES = (
    (51.53, 46.03), (57.15, 65.54), (53.51, 49.42), (53.35, 83.78),
    (56.50, 84.97), (52.29, 104.30), (55.36, 86.09), (48.48, 135.07),
    (43.12, 131.89), (58.60, 49.66), (54.19, 45.18), (54.31, 48.40),
    (53.20, 45.02), (56.85, 53.21), (57.63, 39.87), (57.99, 33.25),
    (54.52, 36.26), (54.63, 39.74), (53.24, 34.36), (51.73, 36.19),
    (52.61, 39.60), (50.60, 36.59), (54.79, 32.05), (56.86, 35.92),
    (60.13, 30.22), (54.71, 20.51), (64.54, 40.55), (68.97, 33.08),
    (61.79, 34.36), (59.22, 39.89), (55.79, 37.25), (44.60, 40.11),
    (45.04, 41.98), (44.05, 43.06), (43.02, 44.68), (43.32, 45.69),
    (43.49, 43.61), (42.98, 47.50), (46.35, 48.04), (46.31, 44.25),
    (55.74, 52.41), (56.14, 47.25), (56.64, 47.89), (56.00, 92.89),
    (51.83, 107.61), (52.03, 113.50), (62.03, 129.73), (53.04, 158.65),
    (59.56, 150.81), (46.96, 142.74), (50.26, 127.54), (61.25, 73.40),
)


def city_bounds(lat, lon):
    return round(lat - .23, 3), round(lon - .36, 3), round(lat + .23, 3), round(lon + .36, 3)


def territory_cells():
    # Keep tiles touching a coastline/border or inside Russia. Segment bounding
    # boxes conservatively keep narrow features and islands at the date line.
    polygons = json.loads(BOUNDARY.read_text(encoding="utf-8"))["coordinates"]
    rings = []
    for polygon in polygons:
        ring = polygon[0]
        xs, ys = zip(*ring)
        rings.append(((min(ys), min(xs), max(ys), max(xs)), tuple(zip(ring, ring[1:]))))
    for south in range(40, 85, 4):
        for west in range(-180, 180, 8):
            north, east = south + 4, min(west + 8, 180)
            cx, cy = (west + east) / 2, (south + north) / 2
            for (y1, x1, y2, x2), edges in rings:
                if south > y2 or y1 > north or west > x2 or x1 > east:
                    continue
                crossing = any(
                    south <= max(ay, by) and min(ay, by) <= north
                    and west <= max(ax, bx) and min(ax, bx) <= east
                    for (ax, ay), (bx, by) in edges
                )
                inside = sum(
                    (ay > cy) != (by > cy) and cx < ax + (bx - ax) * (cy - ay) / (by - ay)
                    for (ax, ay), (bx, by) in edges
                ) % 2
                if crossing or inside:
                    yield south, west, north, east
                    break


REGIONS = (
    LEGACY
    + tuple(city_bounds(lat, lon) for _, lat, lon in MILLION_CITIES[len(LEGACY):])
    + tuple(city_bounds(lat, lon) for lat, lon in SMALLER_CITIES)
    + tuple(territory_cells())
)
