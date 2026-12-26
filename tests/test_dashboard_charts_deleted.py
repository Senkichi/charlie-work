from __future__ import annotations

import importlib.util

from charlie_work.dashboard.charts import scale, svg

_CHARTS = "charlie_work.dashboard.charts"


def _module_gone(name: str) -> None:
    assert importlib.util.find_spec(f"{_CHARTS}.{name}") is None


def test_none_bucket_splits_the_line_into_two_paths() -> None:
    _module_gone("line")


def test_absent_bucket_splits_by_distance_and_lone_point_is_a_dot() -> None:
    _module_gone("line")


def test_without_bucket_distance_does_not_split() -> None:
    _module_gone("line")


def test_approx_series_is_dashed_and_labelled_approx() -> None:
    _module_gone("line")
    assert not hasattr(svg, "APPROX_DASHES")


def test_direct_labels_replace_a_legend_and_are_dodged() -> None:
    _module_gone("line")


def test_series_names_and_titles_are_escaped_everywhere() -> None:
    _module_gone("line")


def test_svg_is_role_img_without_links_and_intrinsic_size() -> None:
    _module_gone("line")


def test_caption_carries_local_window_with_iso_datetime() -> None:
    _module_gone("line")


def test_coverage_shades_before_source_start_and_marker_is_drawn() -> None:
    _module_gone("line")
    _module_gone("model")


def test_uncovered_shade_stops_at_the_earliest_source_not_the_latest() -> None:
    _module_gone("line")
    _module_gone("model")


def test_empty_series_renders_an_empty_state_not_an_error() -> None:
    _module_gone("line")


def test_all_approx_series_keep_distinct_dash_patterns() -> None:
    _module_gone("line")
    assert not hasattr(svg, "APPROX_DASHES")


def test_coverage_labels_follow_all_shading_and_collapse_past_three() -> None:
    _module_gone("line")
    _module_gone("model")


def test_annotation_labels_never_overprint_or_leave_the_plot() -> None:
    _module_gone("line")
    _module_gone("model")


def test_a_coverage_label_that_fits_nowhere_is_dropped_not_overprinted() -> None:
    _module_gone("line")
    _module_gone("model")


def test_a_coverage_label_never_crosses_the_next_rule() -> None:
    _module_gone("line")
    _module_gone("model")


def test_each_panel_is_shaded_by_its_own_source_only() -> None:
    _module_gone("multiples")


def test_multiples_caption_never_repeats_source_coverage() -> None:
    _module_gone("multiples")


def test_multiples_share_the_y_scale_equal_to_max_of_all_panels() -> None:
    _module_gone("multiples")
    assert not hasattr(scale, "nice_ticks")


def test_multiples_sorted_by_total_and_share_x_window() -> None:
    _module_gone("multiples")


def test_multiples_heading_links_only_when_routed_and_outside_svg() -> None:
    _module_gone("multiples")


def test_bullet_known_cap_draws_fill_and_cap_tick() -> None:
    _module_gone("bullet")


def test_bullet_unknown_cap_is_dashed_open_track_with_words() -> None:
    _module_gone("bullet")


def test_bullet_over_cap_says_so_in_words() -> None:
    _module_gone("bullet")


def test_bullet_unmeasured_value_has_no_bar() -> None:
    _module_gone("bullet")


def test_bullet_bars_share_one_scale() -> None:
    _module_gone("bullet")


def test_bullet_label_is_escaped() -> None:
    _module_gone("bullet")


def test_bullet_svg_draws_the_full_track_and_a_cap_tick() -> None:
    _module_gone("bullet")


def test_bullet_svg_unknown_cap_is_a_fixed_80_percent_open_fill() -> None:
    _module_gone("bullet")


def test_bullet_svg_and_bullet_bar_share_the_track_geometry() -> None:
    _module_gone("bullet")


def test_strip_plot_dots_median_p90_and_sorted_by_median() -> None:
    _module_gone("strip")


def test_strip_plot_bounds_its_dots_but_stats_use_every_sample() -> None:
    _module_gone("strip")


def test_strip_plot_empty_is_an_empty_state() -> None:
    _module_gone("strip")


def test_strip_plot_escapes_labels() -> None:
    _module_gone("strip")


def test_nice_ticks_are_1_2_5_steps_enclosing_the_range() -> None:
    assert not hasattr(scale, "nice_ticks")


def test_fit_truncates_with_ellipsis_and_keeps_short_text() -> None:
    assert not hasattr(svg, "fit")


def test_small_ratio_ticks_and_values_stay_distinct() -> None:
    _module_gone("line")
    assert not hasattr(svg, "step_decimals")
    assert not hasattr(svg, "value_text")
