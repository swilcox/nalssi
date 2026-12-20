"""
Alert polygon overlays for the radar viewer.

Warning polygons are drawn in the browser as SVG over the radar stack rather
than fetched as a WMS layer. The geometry is already in hand from alert
collection, so this costs no requests or storage, stays sharp at any size, and
— unlike a server-rendered "active warnings" image — can be shown or hidden per
frame, so a warning appears in the loop at the moment it was issued.

Coordinates are projected into the same EPSG:3857 bounding box the imagery is
requested with, then scaled into the viewer's 100x100 SVG viewBox. Using the
identical box is what keeps polygon edges registered to the radar pixels.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Any

from app.services.imagery.radar import BBox, _to_web_mercator

# Draw order, least to most severe: later entries paint over earlier ones, so a
# tornado warning is never hidden under an overlapping advisory.
_SEVERITY_ORDER = ("unknown", "minor", "moderate", "severe", "extreme")

# Viewer units are percent of the image width; two decimals is 1/10000 of the
# view, well below a pixel at any supported size.
_PRECISION = 2

# Minimum spacing between kept vertices, in viewBox units. Zone outlines carry
# hundreds of vertices, many closer together than a pixel; at the default
# 600 px image, 0.1 is 0.6 px, so dropping them changes nothing visible but
# keeps a 50-zone advisory from bloating the page.
_TOLERANCE = 0.1

# Draw order by kind: area-wide zone outlines go underneath, storm polygons on
# top, since a storm polygon is the more specific and more urgent shape.
_KIND_ORDER = ("zone", "polygon")


def _load(geometry: dict | str | None) -> dict | None:
    """Accept a GeoJSON dict or its serialized form (as stored in the DB)."""
    if geometry is None:
        return None
    if isinstance(geometry, str):
        try:
            geometry = json.loads(geometry)
        except (json.JSONDecodeError, TypeError):
            return None
    return geometry if isinstance(geometry, dict) else None


def _polygons(geometry: dict) -> list[list]:
    """Normalize Polygon / MultiPolygon into a list of polygons (lists of rings)."""
    coords = geometry.get("coordinates")
    if not isinstance(coords, list):
        return []
    kind = geometry.get("type")
    if kind == "Polygon":
        return [coords]
    if kind == "MultiPolygon":
        return [p for p in coords if isinstance(p, list)]
    return []


def _project_ring(ring: Any, bbox: BBox) -> list[tuple[float, float]] | None:
    """Project one GeoJSON ring into viewBox units, or None if degenerate."""
    if not isinstance(ring, list):
        return None
    min_x, min_y, max_x, max_y = bbox
    width, height = max_x - min_x, max_y - min_y
    points = []
    for position in ring:
        try:
            lon, lat = float(position[0]), float(position[1])
        except (TypeError, ValueError, IndexError):
            return None
        x, y = _to_web_mercator(lat, lon)
        # SVG y grows downward; map y grows north.
        points.append((100.0 * (x - min_x) / width, 100.0 * (max_y - y) / height))
    points = _simplify(points)
    return points if len(points) >= 3 else None


def _simplify(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    """Drop vertices closer than the tolerance to the last one kept."""
    if not points:
        return points
    kept = [points[0]]
    limit = _TOLERANCE * _TOLERANCE
    for x, y in points[1:]:
        last_x, last_y = kept[-1]
        if (x - last_x) ** 2 + (y - last_y) ** 2 >= limit:
            kept.append((x, y))
    return kept


def _intersects_view(points: list[tuple[float, float]]) -> bool:
    """Bounding-box test against the 0..100 viewBox."""
    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    return max(xs) >= 0 and min(xs) <= 100 and max(ys) >= 0 and min(ys) <= 100


def _ring_path(points: list[tuple[float, float]]) -> str:
    fmt = f"{{:.{_PRECISION}f}},{{:.{_PRECISION}f}}"
    head, *rest = points
    return (
        "M"
        + fmt.format(*head)
        + " "
        + " ".join("L" + fmt.format(*p) for p in rest)
        + " Z"
    )


def geometry_to_svg_paths(geometry: dict | str | None, bbox: BBox) -> list[str]:
    """
    Project GeoJSON into SVG path data for the radar viewer.

    Each polygon becomes one path; its holes are extra subpaths in the same
    path, rendered as holes by ``fill-rule: evenodd``. Polygons wholly outside
    the view are dropped to keep the page small. Anything that isn't a usable
    Polygon or MultiPolygon yields no paths rather than raising — a malformed
    upstream geometry should cost the overlay, not the page.

    Args:
        geometry: GeoJSON geometry dict, its JSON string, or None
        bbox: EPSG:3857 bounding box the imagery was requested with

    Returns:
        List of SVG path ``d`` strings in 0..100 viewBox units.
    """
    data = _load(geometry)
    if not data:
        return []

    paths = []
    for polygon in _polygons(data):
        rings = [_project_ring(ring, bbox) for ring in polygon]
        if not rings or rings[0] is None:
            continue
        if not _intersects_view(rings[0]):
            continue
        paths.append(" ".join(_ring_path(r) for r in rings if r is not None))
    return paths


def _as_utc(value: datetime) -> datetime:
    """SQLite reads timezone-aware columns back naive; alerts are stored in UTC."""
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _severity_key(severity: str | None) -> str:
    key = (severity or "unknown").lower()
    return key if key in _SEVERITY_ORDER else "unknown"


def zone_keys(alert: Any) -> list[str]:
    """Read an alert's stored zone keys, tolerating null or malformed JSON."""
    raw = getattr(alert, "affected_zones", None)
    if not raw:
        return []
    try:
        keys = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return []
    if not isinstance(keys, list):
        return []
    return [k for k in keys if isinstance(k, str)]


def _alert_paths(
    alert: Any, bbox: BBox, zone_shapes: dict[str, str | None]
) -> tuple[str, list[str]]:
    """
    Resolve an alert to (kind, paths).

    The alert's own polygon wins when present. Otherwise each of its zones that
    has a cached shape contributes its own path; zones are not merged, so
    adjacent zones show their shared border, which coincides with the county
    lines on the basemap anyway.
    """
    if alert.geometry:
        return "polygon", geometry_to_svg_paths(alert.geometry, bbox)
    paths: list[str] = []
    for key in zone_keys(alert):
        paths.extend(geometry_to_svg_paths(zone_shapes.get(key), bbox))
    return "zone", paths


def build_alert_overlays(
    alerts: Iterable[Any],
    bbox: BBox,
    window_start: datetime,
    window_end: datetime,
    zone_shapes: dict[str, str | None] | None = None,
) -> list[dict]:
    """
    Build the overlays to draw over a radar loop.

    An alert is included when it has a shape inside the view and its
    effective..expires span overlaps the loop's time window at all; the viewer
    then shows it only on the frames inside that span. The shape is the
    alert's own polygon (storm-based warnings) or, failing that, the cached
    boundaries of the zones it names (watches, advisories and the like).

    Args:
        alerts: Alert rows (anything with event, headline, severity, effective,
            expires, geometry and affected_zones attributes)
        bbox: EPSG:3857 bounding box of the view
        window_start: Time of the loop's first frame
        window_end: Time of the loop's last frame
        zone_shapes: Zone key to GeoJSON string, for zone-based alerts

    Returns:
        Overlay dicts, zone outlines before storm polygons and least severe
        first within each, so the most specific and severe paints on top.
    """
    start, end = _as_utc(window_start), _as_utc(window_end)
    shapes = zone_shapes or {}
    overlays = []
    for alert in alerts:
        if alert.effective is None or alert.expires is None:
            continue
        effective, expires = _as_utc(alert.effective), _as_utc(alert.expires)
        if effective > end or expires <= start:
            continue
        kind, paths = _alert_paths(alert, bbox, shapes)
        if not paths:
            continue
        overlays.append(
            {
                "kind": kind,
                "event": alert.event,
                "headline": alert.headline,
                "severity": _severity_key(alert.severity),
                "effective": effective.isoformat(),
                "expires": expires.isoformat(),
                "paths": paths,
            }
        )

    overlays.sort(
        key=lambda o: (
            _KIND_ORDER.index(o["kind"]),
            _SEVERITY_ORDER.index(o["severity"]),
        )
    )
    return overlays
