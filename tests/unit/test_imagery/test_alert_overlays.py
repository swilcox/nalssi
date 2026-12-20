"""
Unit tests for projecting alert polygons onto the radar viewer.
"""

import json
import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.services.imagery.overlays import build_alert_overlays, geometry_to_svg_paths
from app.services.imagery.radar import bbox_for

LAT, LON, SPAN_KM = 45.0, -93.0, 100.0
BBOX = bbox_for(LAT, LON, SPAN_KM)


def _points(path: str) -> list[tuple[float, float]]:
    """Pull the coordinate pairs back out of an SVG path string."""
    nums = [float(n) for n in re.findall(r"-?\d+(?:\.\d+)?", path)]
    return list(zip(nums[0::2], nums[1::2], strict=True))


def _square(lon: float, lat: float, d: float = 0.05) -> list[list[float]]:
    return [
        [lon - d, lat - d],
        [lon + d, lat - d],
        [lon + d, lat + d],
        [lon - d, lat + d],
        [lon - d, lat - d],
    ]


@pytest.mark.unit
class TestGeometryToSvgPaths:
    def test_center_lands_on_center_pixel(self):
        ring = [[LON, LAT], [LON + 0.01, LAT], [LON, LAT + 0.01], [LON, LAT]]
        paths = geometry_to_svg_paths({"type": "Polygon", "coordinates": [ring]}, BBOX)
        assert len(paths) == 1
        x, y = _points(paths[0])[0]
        assert x == pytest.approx(50, abs=0.01)
        assert y == pytest.approx(50, abs=0.01)

    def test_north_is_up_and_ground_distance_is_preserved(self):
        """
        25 km north of center on a 100 km view is a quarter of the way down
        from the top. This only holds with the cos(latitude) correction that
        bbox_for applies, so it guards the projection matching the imagery.
        """
        north = LAT + 25 / 111.2
        east = LON + 25 / (111.2 * 0.7071)
        ring = [[LON, north], [east, LAT], [LON, LAT], [LON, north]]
        paths = geometry_to_svg_paths({"type": "Polygon", "coordinates": [ring]}, BBOX)
        pts = _points(paths[0])
        assert pts[0][0] == pytest.approx(50, abs=0.05)
        assert pts[0][1] == pytest.approx(25, abs=0.5)
        assert pts[1][0] == pytest.approx(75, abs=0.5)
        assert pts[1][1] == pytest.approx(50, abs=0.05)

    def test_polygon_with_hole_is_one_path_with_two_subpaths(self):
        outer = _square(LON, LAT, 0.2)
        hole = _square(LON, LAT, 0.05)
        paths = geometry_to_svg_paths(
            {"type": "Polygon", "coordinates": [outer, hole]}, BBOX
        )
        assert len(paths) == 1
        assert paths[0].count("M") == 2
        assert paths[0].count("Z") == 2

    def test_multipolygon_yields_one_path_per_polygon(self):
        geometry = {
            "type": "MultiPolygon",
            "coordinates": [[_square(LON - 0.1, LAT)], [_square(LON + 0.1, LAT)]],
        }
        assert len(geometry_to_svg_paths(geometry, BBOX)) == 2

    def test_polygon_entirely_outside_the_view_is_dropped(self):
        geometry = {
            "type": "MultiPolygon",
            "coordinates": [[_square(LON, LAT)], [_square(LON + 5, LAT + 5)]],
        }
        assert len(geometry_to_svg_paths(geometry, BBOX)) == 1

    def test_polygon_overlapping_the_edge_is_kept(self):
        """A warning straddling the view edge still shows its visible part."""
        geometry = {"type": "Polygon", "coordinates": [_square(LON + 0.7, LAT, 0.2)]}
        assert len(geometry_to_svg_paths(geometry, BBOX)) == 1

    @pytest.mark.parametrize(
        "geometry",
        [
            None,
            {},
            {"type": "Point", "coordinates": [LON, LAT]},
            {"type": "Polygon"},
            {"type": "Polygon", "coordinates": []},
            {"type": "Polygon", "coordinates": [[[LON, LAT]]]},
        ],
    )
    def test_unusable_geometry_yields_nothing(self, geometry):
        assert geometry_to_svg_paths(geometry, BBOX) == []

    def test_accepts_serialized_json(self):
        geometry = {"type": "Polygon", "coordinates": [_square(LON, LAT)]}
        assert geometry_to_svg_paths(json.dumps(geometry), BBOX) == (
            geometry_to_svg_paths(geometry, BBOX)
        )

    def test_malformed_json_yields_nothing(self):
        assert geometry_to_svg_paths("{not json", BBOX) == []


NOW = datetime(2026, 6, 1, 18, 0, tzinfo=UTC)
WINDOW = (NOW - timedelta(hours=2), NOW)


def _alert(**overrides):
    fields = {
        "id": "a1",
        "event": "Tornado Warning",
        "headline": "Tornado Warning for Test County",
        "severity": "Extreme",
        "effective": NOW - timedelta(minutes=30),
        "expires": NOW + timedelta(minutes=15),
        "geometry": json.dumps({"type": "Polygon", "coordinates": [_square(LON, LAT)]}),
        "affected_zones": None,
    }
    fields.update(overrides)
    return SimpleNamespace(**fields)


@pytest.mark.unit
class TestBuildAlertOverlays:
    def test_builds_an_overlay_with_its_time_window(self):
        [overlay] = build_alert_overlays([_alert()], BBOX, *WINDOW)
        assert overlay["event"] == "Tornado Warning"
        assert overlay["severity"] == "extreme"
        assert overlay["effective"] == (NOW - timedelta(minutes=30)).isoformat()
        assert overlay["expires"] == (NOW + timedelta(minutes=15)).isoformat()
        assert len(overlay["paths"]) == 1

    def test_alert_without_geometry_is_skipped(self):
        assert build_alert_overlays([_alert(geometry=None)], BBOX, *WINDOW) == []

    def test_alert_outside_the_view_is_skipped(self):
        far = json.dumps({"type": "Polygon", "coordinates": [_square(LON + 5, LAT)]})
        assert build_alert_overlays([_alert(geometry=far)], BBOX, *WINDOW) == []

    def test_alert_that_expired_before_the_loop_is_skipped(self):
        stale = _alert(
            effective=NOW - timedelta(hours=4), expires=NOW - timedelta(hours=3)
        )
        assert build_alert_overlays([stale], BBOX, *WINDOW) == []

    def test_alert_issued_after_the_loop_is_skipped(self):
        future = _alert(effective=NOW + timedelta(minutes=5))
        assert build_alert_overlays([future], BBOX, *WINDOW) == []

    def test_alert_partly_inside_the_loop_is_kept(self):
        """Expired mid-loop: it should still show on the earlier frames."""
        ended = _alert(
            effective=NOW - timedelta(hours=3), expires=NOW - timedelta(hours=1)
        )
        assert len(build_alert_overlays([ended], BBOX, *WINDOW)) == 1

    def test_naive_datetimes_from_sqlite_are_treated_as_utc(self):
        naive = _alert(
            effective=(NOW - timedelta(minutes=30)).replace(tzinfo=None),
            expires=(NOW + timedelta(minutes=15)).replace(tzinfo=None),
        )
        [overlay] = build_alert_overlays([naive], BBOX, *WINDOW)
        assert overlay["effective"].endswith("+00:00")

    def test_most_severe_is_drawn_last_so_it_sits_on_top(self):
        alerts = [
            _alert(id="x", severity="Extreme"),
            _alert(id="m", severity="Minor"),
            _alert(id="s", severity="Severe"),
            _alert(id="u", severity="Unknown"),
        ]
        order = [o["severity"] for o in build_alert_overlays(alerts, BBOX, *WINDOW)]
        assert order == ["unknown", "minor", "severe", "extreme"]


@pytest.mark.unit
class TestSimplification:
    def test_points_closer_than_the_tolerance_are_dropped(self):
        """
        Zone outlines carry hundreds of vertices, many far closer together than
        a pixel at the viewer's size. Dense runs collapse; the shape survives.
        """
        # 1000 vertices ~0.03 viewBox units apart: far denser than a pixel.
        dense = [[LON - 0.02 + i * 0.00004, LAT] for i in range(1000)]
        ring = [*dense, [LON + 0.2, LAT + 0.2], [LON - 0.2, LAT + 0.2], dense[0]]
        [path] = geometry_to_svg_paths({"type": "Polygon", "coordinates": [ring]}, BBOX)
        pts = _points(path)
        assert len(pts) < 100
        # The far corners are kept.
        assert any(p[1] < 40 for p in pts)

    def test_ring_collapsed_below_three_points_is_dropped(self):
        tiny = _square(LON, LAT, 0.00001)
        geometry = {"type": "Polygon", "coordinates": [tiny]}
        assert geometry_to_svg_paths(geometry, BBOX) == []


ZONE = {"type": "Polygon", "coordinates": [_square(LON, LAT, 0.3)]}


@pytest.mark.unit
class TestZoneOverlays:
    """Zone-based alerts are drawn from cached zone shapes, as outlines."""

    def _zone_alert(self, zones, **overrides):
        fields = {
            "id": "z",
            "event": "Winter Storm Warning",
            "severity": "Moderate",
            "geometry": None,
            "affected_zones": json.dumps(zones),
        }
        fields.update(overrides)
        return _alert(**fields)

    def test_zone_alert_is_drawn_from_its_zone_shapes(self):
        shapes = {"forecast/MNZ060": json.dumps(ZONE)}
        [overlay] = build_alert_overlays(
            [self._zone_alert(["forecast/MNZ060"])], BBOX, *WINDOW, zone_shapes=shapes
        )
        assert overlay["kind"] == "zone"
        assert overlay["event"] == "Winter Storm Warning"
        assert len(overlay["paths"]) == 1

    def test_each_zone_contributes_its_own_path(self):
        shapes = {
            "forecast/MNZ060": json.dumps(ZONE),
            "forecast/MNZ061": json.dumps(
                {"type": "Polygon", "coordinates": [_square(LON + 0.2, LAT)]}
            ),
        }
        [overlay] = build_alert_overlays(
            [self._zone_alert(["forecast/MNZ060", "forecast/MNZ061"])],
            BBOX,
            *WINDOW,
            zone_shapes=shapes,
        )
        assert len(overlay["paths"]) == 2

    def test_uncached_or_empty_zones_are_skipped(self):
        shapes = {"forecast/MNZ060": None}
        alert = self._zone_alert(["forecast/MNZ060", "forecast/MNZ999"])
        assert build_alert_overlays([alert], BBOX, *WINDOW, zone_shapes=shapes) == []

    def test_zone_alerts_need_shapes_to_draw(self):
        assert (
            build_alert_overlays([self._zone_alert(["forecast/MNZ060"])], BBOX, *WINDOW)
            == []
        )

    def test_own_polygon_wins_over_zones(self):
        alert = _alert(affected_zones=json.dumps(["forecast/MNZ060"]))
        shapes = {"forecast/MNZ060": json.dumps(ZONE)}
        [overlay] = build_alert_overlays([alert], BBOX, *WINDOW, zone_shapes=shapes)
        assert overlay["kind"] == "polygon"

    def test_malformed_zone_list_is_ignored(self):
        alert = _alert(geometry=None, affected_zones="{not json")
        assert (
            build_alert_overlays(
                [alert], BBOX, *WINDOW, zone_shapes={"x": json.dumps(ZONE)}
            )
            == []
        )

    def test_storm_polygons_draw_above_zone_outlines(self):
        """
        A minor storm polygon is more specific than an extreme area-wide
        warning, and its faint fill must not sit under the zone outline.
        """
        alerts = [
            _alert(id="p", severity="Minor"),
            self._zone_alert(["forecast/MNZ060"], severity="Extreme"),
        ]
        shapes = {"forecast/MNZ060": json.dumps(ZONE)}
        kinds = [
            o["kind"]
            for o in build_alert_overlays(alerts, BBOX, *WINDOW, zone_shapes=shapes)
        ]
        assert kinds == ["zone", "polygon"]
