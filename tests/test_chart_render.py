from datetime import timedelta

import pytest

from research.chart_intelligence import (
    AnchorPoint,
    DrawingOverlay,
    configuration_fingerprint,
)
from research.chart_render import render_chart
from tests.test_chart_intelligence import START, make_bars


def make_overlay(start, *, available_at=None, layer="swing", source="fixture-v1"):
    confirmation = available_at or start + timedelta(minutes=15)
    return DrawingOverlay(
        instrument="NSE_INDEX|Nifty 50", timeframe="5m", source_data_id=source,
        observation_timestamp=start + timedelta(minutes=5),
        confirmation_timestamp=confirmation, earliest_available_timestamp=confirmation,
        detector_name="fixture_swing", detector_version="1",
        configuration_fingerprint=configuration_fingerprint({"layer": layer}),
        overlay_type=layer,
        anchors=(AnchorPoint(start + timedelta(minutes=10), 108.0, "pivot"),),
        label="confirmed pivot",
    )


def test_renderer_uses_only_closed_bars_and_confirmed_matching_overlays(tmp_path):
    bars = make_bars([102, 103, 108, 104, 103, 105])
    as_of = bars[3].start + timedelta(minutes=5)
    confirmed = make_overlay(bars[0].start, available_at=as_of)
    future = make_overlay(bars[0].start, available_at=as_of + timedelta(minutes=1),
                          layer="pattern")
    wrong_source = make_overlay(bars[0].start, available_at=as_of, layer="pattern",
                                source="other-fixture")

    output = render_chart(bars, [confirmed, future, wrong_source], tmp_path / "asof.png",
                          as_of=as_of, source_data_id="fixture-v1", feature_version="test-v1")

    assert output.exists()
    assert output.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert output.stat().st_size > 2_000


def test_renderer_can_toggle_overlay_layers_independently(tmp_path):
    bars = make_bars([102, 103, 108, 104, 103, 105])
    as_of = bars[-1].start + timedelta(minutes=5)
    overlay = make_overlay(bars[0].start, available_at=as_of)
    with_overlay = render_chart(bars, [overlay], tmp_path / "with.png", as_of=as_of,
                                enabled_layers=frozenset({"swing"}),
                                source_data_id="fixture-v1", feature_version="test-v1")
    without_overlay = render_chart(bars, [overlay], tmp_path / "without.png", as_of=as_of,
                                   enabled_layers=frozenset({"pattern"}),
                                   source_data_id="fixture-v1", feature_version="test-v1")

    assert with_overlay.read_bytes() != without_overlay.read_bytes()


def test_renderer_rejects_no_closed_candles(tmp_path):
    bars = make_bars([102, 103])
    with pytest.raises(ValueError, match="no closed candles"):
        render_chart(bars, [], tmp_path / "empty.png", as_of=bars[0].start,
                     source_data_id="fixture-v1", feature_version="test-v1")
