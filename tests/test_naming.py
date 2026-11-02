from __future__ import annotations

from pathlib import Path

from series_dl.models import Episode
from series_dl.naming import (
    dest_path,
    format_episode_stem,
    sanitize_component,
    unique_path,
)


def episode(**overrides) -> Episode:
    values = dict(
        id="e1",
        series_title="Breaking Bad",
        season=1,
        episode=2,
        title="Cat's in the Bag",
    )
    values.update(overrides)
    return Episode(**values)


def test_stem_with_episode_title() -> None:
    assert (
        format_episode_stem(episode()) == "Breaking Bad - S01E02 - Cat's in the Bag"
    )


def test_stem_without_episode_title() -> None:
    assert format_episode_stem(episode(), include_title=False) == "Breaking Bad - S01E02"


def test_stem_when_title_missing() -> None:
    assert format_episode_stem(episode(title=None)) == "Breaking Bad - S01E02"


def test_stem_zero_pads_numbers() -> None:
    stem = format_episode_stem(episode(season=12, episode=7))
    assert stem.startswith("Breaking Bad - S12E07")


def test_stem_strips_duplicate_title() -> None:
    stem = format_episode_stem(episode(title="Breaking Bad"))
    assert stem == "Breaking Bad - S01E02"


def test_sanitize_replaces_illegal_characters() -> None:
    assert sanitize_component('a:b/c\\d*e?f"g<h>i|j') == "a_b_c_d_e_f_g_h_i_j"


def test_sanitize_collapses_whitespace() -> None:
    assert sanitize_component("  lots   of   space  ") == "lots of space"


def test_sanitize_empty_falls_back() -> None:
    assert sanitize_component("   ") == "Untitled"


def test_sanitize_windows_reserved_names() -> None:
    assert sanitize_component("CON", is_windows=True) == "_CON"
    assert sanitize_component("lpt9.txt", is_windows=True).startswith("_lpt9")


def test_sanitize_windows_trailing_dots_and_spaces() -> None:
    assert sanitize_component("name. ", is_windows=True) == "name"
    assert sanitize_component("name...", is_windows=False) == "name..."


def test_sanitize_max_length() -> None:
    assert len(sanitize_component("x" * 400)) == 120


def test_dest_path_uses_extension() -> None:
    path = dest_path(Path("/tmp/dl"), episode())
    assert path == Path("/tmp/dl/Breaking Bad/Breaking Bad - S01E02 - Cat's in the Bag.mkv")


def test_dest_path_sanitizes_series_folder() -> None:
    path = dest_path("/tmp/dl", episode(series_title="What/If?"), is_windows=False)
    assert path.parent == Path("/tmp/dl/What_If_")


def test_dest_path_custom_extension_without_dot() -> None:
    path = dest_path("/tmp/dl", episode(), extension="mp4")
    assert path.suffix == ".mp4"


def test_unique_path_appends_counter(tmp_path: Path) -> None:
    original = tmp_path / "Show - S01E01.mkv"
    original.write_text("x")
    assert unique_path(original) == tmp_path / "Show - S01E01 (2).mkv"

    (tmp_path / "Show - S01E01 (2).mkv").write_text("x")
    assert unique_path(original) == tmp_path / "Show - S01E01 (3).mkv"


def test_unique_path_returns_original_when_free(tmp_path: Path) -> None:
    path = tmp_path / "free.mkv"
    assert unique_path(path) == path
