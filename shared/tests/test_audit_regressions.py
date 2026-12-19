# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Regression tests for the prioritized systems-audit fixes."""

from __future__ import annotations

import math
import os
import time
from collections import OrderedDict
from pathlib import Path
from unittest.mock import patch

import pytest

from phonology_shared.data.inventory import (
    Inventory,
    ValidationError,
    atomic_write_json,
    parse_inventory_json_text,
)
from phonology_shared.data.limits import (
    MAX_INVENTORY_FILE_BYTES,
    MAX_SEQUENCE_LEN,
)
from phonology_shared.editor.grid import (
    SELECTION_SHAPE_EMPTY,
    SELECTION_SHAPE_SINGLE_CELL,
    classify_selection,
    grid_to_inventory,
)
from phonology_shared.editor.phoible_provider import (
    PhoibleProvider,
    materialize_phoible_inventory,
)
from phonology_shared.editor.providers import GeneratedInventory
from phonology_shared.editor.source_input import normalize_source_input
from phonology_shared.presentation.layout import (
    _optimal_contiguous_partition,
    scaled_handle_w,
)
from phonology_shared.presentation.source_link import (
    SourceLink,
    classify_source,
)
from phonology_shared.presentation.view_models import (
    summarize_segment_selection,
)
from phonology_shared.theory.feature_engine import (
    _BUNDLE_CACHE_MAXSIZE,
    FeatureEngine,
    MatchMode,
)


def test_bibtex_redos_is_fast_and_capped() -> None:
    payload = "@article{k, " + "a" * 20_000 + " "
    t0 = time.perf_counter()
    out = normalize_source_input(payload)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert out == payload.strip()
    assert elapsed_ms < 50.0

    huge = "@article{k, title={T}, " + " " * 60_000 + "}"
    assert normalize_source_input(huge) == huge.strip()


def test_parse_inventory_json_text_size_cap() -> None:
    oversized = " " * (MAX_INVENTORY_FILE_BYTES + 1)
    with pytest.raises(ValidationError, match="limit"):
        parse_inventory_json_text(oversized, "upload.json")

    # Multibyte UTF-8 under char limit but over byte limit.
    # Each U+00E9 is 2 bytes in UTF-8.
    n_chars = MAX_INVENTORY_FILE_BYTES // 2 + 1
    multibyte = "é" * n_chars
    with pytest.raises(ValidationError, match="limit"):
        parse_inventory_json_text(multibyte, "upload.json")


def test_parse_inventory_json_text_recursion_error() -> None:
    nested = "[" * 10_000 + "]" * 10_000
    with pytest.raises(ValidationError, match="nesting"):
        parse_inventory_json_text(nested, "deep.json")

    # Leading closing brackets must not hide subsequent deep nesting.
    masked = "]" * 100 + "[" * 65 + "]" * 65
    with pytest.raises(ValidationError, match="nesting"):
        parse_inventory_json_text(masked, "masked.json")

    # Brackets inside JSON string literals do not count toward depth.
    in_string = '{"note": "' + "[" * 100 + '"}'
    assert parse_inventory_json_text(in_string, "ok.json") == {
        "note": "[" * 100
    }


def test_inventory_load_rejects_non_regular_and_oversized(
    tmp_path: Path,
) -> None:
    with pytest.raises(ValidationError, match="not a regular file"):
        Inventory.load(str(tmp_path))

    # Simulate Windows os.open() raising PermissionError on a directory.
    with patch("os.open", side_effect=PermissionError(13, "denied")):
        with pytest.raises(ValidationError, match="not a regular file"):
            Inventory.load(str(tmp_path))

    if hasattr(os, "mkfifo"):
        fifo = tmp_path / "pipe.json"
        os.mkfifo(fifo)
        with pytest.raises(ValidationError, match="not a regular file"):
            Inventory.load(str(fifo))

    big = tmp_path / "big.json"
    with big.open("wb") as f:
        f.truncate(MAX_INVENTORY_FILE_BYTES + 1)
    with pytest.raises(ValidationError, match="limit"):
        Inventory.load(str(big))


def test_atomic_write_json_never_calls_os_umask(tmp_path: Path) -> None:
    target = tmp_path / "inv.json"
    with patch("os.umask", side_effect=AssertionError("os.umask called")):
        atomic_write_json(target, {"ok": True})
    assert target.is_file()


def _five_feature_min_size_2_engine() -> FeatureEngine:
    # Target {"t"} has all 5 features "+".
    # Minimum bundle size is 2: {f1:+, f2:+}, {f1:+, f3:+}, etc.
    # With DFS ordering, {f1:+, f2:+, f3:+} can be found before size-2
    # bundles when hitting max_bundles early.
    inv = Inventory.parse(
        {
            "features": ["f1", "f2", "f3", "f4", "f5"],
            "segments": {
                "t": {"f1": "+", "f2": "+", "f3": "+", "f4": "+", "f5": "+"},
                "a": {"f1": "+", "f2": "-", "f3": "-", "f4": "+", "f5": "+"},
                "b": {"f1": "-", "f2": "+", "f3": "+", "f4": "-", "f5": "-"},
                "c": {"f1": "+", "f2": "+", "f3": "-", "f4": "-", "f5": "-"},
                "d": {"f1": "+", "f2": "-", "f3": "+", "f4": "-", "f5": "-"},
                "e": {"f1": "-", "f2": "-", "f3": "+", "f4": "+", "f5": "-"},
                "g": {"f1": "-", "f2": "-", "f3": "-", "f4": "-", "f5": "+"},
            },
        }
    )
    return FeatureEngine(inv)


def test_find_all_minimal_bundles_respects_minimality_with_cap() -> None:
    eng = _five_feature_min_size_2_engine()
    all_min = eng.find_all_minimal_bundles(["t"])
    min_size = min(len(b) for b in all_min)
    assert min_size == 2

    eng_one = _five_feature_min_size_2_engine()
    one = eng_one.find_all_minimal_bundles(["t"], max_bundles=1)
    assert len(one) == 1
    assert len(one[0]) == 2
    assert eng_one.find_segments(one[0]) == ["t"]
    # Truncated result must not be cached.
    assert (frozenset(["t"]), MatchMode.STRICT) not in eng_one._bundle_cache

    eng_two = _five_feature_min_size_2_engine()
    two = eng_two.find_all_minimal_bundles(["t"], max_bundles=2)
    assert len(two) == 2
    assert all(len(b) == 2 for b in two)
    for b in two:
        assert eng_two.find_segments(b) == ["t"]
    assert (frozenset(["t"]), MatchMode.STRICT) not in eng_two._bundle_cache


def test_find_all_minimal_bundles_cache_hit_respects_max_bundles() -> None:
    hayes_path = (
        Path(__file__).resolve().parents[2]
        / "desktop"
        / "inventories"
        / "hayes_features.json"
    )
    eng_cold = FeatureEngine.from_path(str(hayes_path))
    cold_two = eng_cold.find_all_minimal_bundles(
        ["b͡d"], mode=MatchMode.STRICT, max_bundles=2
    )
    assert len(cold_two) == 2

    eng_warm = FeatureEngine.from_path(str(hayes_path))
    full = eng_warm.find_all_minimal_bundles(["b͡d"], mode=MatchMode.STRICT)
    assert len(full) == 4
    warm_two = eng_warm.find_all_minimal_bundles(
        ["b͡d"], mode=MatchMode.STRICT, max_bundles=2
    )
    assert len(warm_two) == 2
    assert warm_two == full[:2]
    assert (
        eng_warm.find_all_minimal_bundles(
            ["b͡d"], mode=MatchMode.STRICT, max_bundles=0
        )
        == ()
    )


def test_parse_inventory_json_text_large_int_raises_validation_error() -> None:
    huge_int = '{"x": ' + "9" * 4500 + "}"
    with pytest.raises(ValidationError, match="invalid JSON"):
        parse_inventory_json_text(huge_int, "huge_int.json")


def test_phoible_2251_wildcard_bundles_untruncated() -> None:
    from phonology_shared.editor.phoible_provider import (
        PhoibleSnapshotNotAvailable,
        default_phoible_provider,
        materialize_phoible_inventory,
    )

    try:
        prov = default_phoible_provider()
        inv = materialize_phoible_inventory(prov, "2251")
    except PhoibleSnapshotNotAvailable as exc:
        pytest.skip(f"PHOIBLE provider unavailable: {exc}")
    eng = FeatureEngine(inv)
    t0 = time.perf_counter()
    bundles = eng.find_all_minimal_bundles(["iːɛ"], mode=MatchMode.WILDCARD)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert len(bundles) == 73
    assert elapsed_ms < 200.0


def test_inventory_loaded_message_pluralization() -> None:
    from phonology_shared.presentation.mode_logic import (
        inventory_loaded_message,
    )

    assert (
        inventory_loaded_message(name="Tiny", n_segments=1, n_features=1)
        == "Tiny: 1 segment × 1 feature"
    )
    assert (
        inventory_loaded_message(name="Pair", n_segments=2, n_features=3)
        == "Pair: 2 segments × 3 features"
    )


def test_legacy_secondary_omitted_primary_feature() -> None:
    inv = Inventory.parse(
        {
            "features": ["Voice", "Nasal"],
            "segments": {"b": {"Voice": "+"}},
            "metadata": {"segment_secondary": {"b": {"Nasal": "+"}}},
        }
    )
    assert inv.sequences("b")["Nasal"] == ("0", "+")


def test_sequence_onset_mismatch_rejected_at_parse() -> None:
    with pytest.raises(ValidationError, match="onset"):
        Inventory.parse(
            {
                "features": ["Nasal"],
                "segments": {"mb": {"Nasal": "-"}},
                "metadata": {"segment_sequences": {"mb": {"Nasal": ["+"]}}},
            }
        )


def test_strict_completion_drops_dual_polarity_contour_features() -> None:
    # Selected {"a", "b"} both contour on "f" (+ and -), share "g"=+,
    # and differ on "h". Outside "c" has f=+, g=+; "d" has f=-, g=+.
    # So {"a", "b"} is NOT a natural class. Without dropping dual-polarity
    # "f", intersecting +f & -f & +g would falsely return {"a", "b"}.
    # Dropping dual "f" leaves only "g"=+, matching {"a", "b", "c", "d"}.
    inv = Inventory.parse(
        {
            "features": ["f", "g", "h"],
            "segments": {
                "a": {"f": "+", "g": "+", "h": "+"},
                "b": {"f": "+", "g": "+", "h": "-"},
                "c": {"f": "+", "g": "+", "h": "0"},
                "d": {"f": "-", "g": "+", "h": "0"},
                "e": {"f": "+", "g": "-", "h": "0"},
            },
            "metadata": {
                "segment_sequences": {
                    "a": {"f": ["+", "-"]},
                    "b": {"f": ["+", "-"]},
                }
            },
        }
    )
    eng = FeatureEngine(inv)
    comp = eng.complete_to_minimal_natural_class(
        ["a", "b"], mode=MatchMode.STRICT
    )
    assert comp.status == "one_minimal_completion"
    completed = ["a", "b", *comp.additions[0]]
    assert set(completed) == {"a", "b", "c", "d"}
    assert eng.is_natural_class(completed, mode=MatchMode.STRICT)[0]


def test_mode_string_coercion_at_public_entry_points() -> None:
    inv = Inventory.parse(
        {
            "features": ["F", "Zero"],
            "segments": {
                "a": {"F": "+", "Zero": "0"},
                "b": {"F": "0", "Zero": "0"},
                "c": {"F": "-", "Zero": "0"},
            },
        }
    )
    eng = FeatureEngine(inv)
    assert eng.find_segments({"F": "+"}, mode="wildcard") == [  # type: ignore[arg-type]
        "a",
        "b",
    ]
    assert eng.find_all_minimal_bundles(
        ["a", "b"], mode="wildcard"  # type: ignore[arg-type]
    ) == ({"F": "+"},)
    assert eng.is_natural_class(["a", "b"], mode="wildcard")[  # type: ignore[arg-type]
        0
    ]
    assert eng.compute_natural_class(
        ["a", "b"], mode="wildcard"  # type: ignore[arg-type]
    ) == {"F": "+"}
    assert (
        eng.complete_to_minimal_natural_class(
            ["a", "b"], mode="wildcard"  # type: ignore[arg-type]
        ).status
        == "already_natural_class"
    )
    assert eng.active_features_for_mode("wildcard") == (  # type: ignore[arg-type]
        "F",
        "Zero",
    )


def test_bundle_cache_is_bounded_lru() -> None:
    # 10 features -> 2^10 distinct subsets possible; cap is 512.
    feats = [f"f{i}" for i in range(10)]
    segs = {
        f"s{i}": {f: "+" if (i >> b) & 1 else "-" for b, f in enumerate(feats)}
        for i in range(16)
    }
    eng = FeatureEngine(Inventory.parse({"features": feats, "segments": segs}))
    assert isinstance(eng._bundle_cache, OrderedDict)
    seg_names = list(segs)
    count = 0
    for i in range(len(seg_names)):
        for j in range(i + 1, len(seg_names)):
            for k in range(j + 1, len(seg_names)):
                eng.find_all_minimal_bundles(
                    [seg_names[i], seg_names[j], seg_names[k]]
                )
                count += 1
                if count >= _BUNDLE_CACHE_MAXSIZE + 40:
                    break
            if count >= _BUNDLE_CACHE_MAXSIZE + 40:
                break
        if count >= _BUNDLE_CACHE_MAXSIZE + 40:
            break
    assert len(eng._bundle_cache) == _BUNDLE_CACHE_MAXSIZE


def test_find_nearest_segments_non_positive_n() -> None:
    inv = Inventory.parse(
        {
            "features": ["F"],
            "segments": {"a": {"F": "+"}, "b": {"F": "-"}},
        }
    )
    eng = FeatureEngine(inv)
    assert eng.find_nearest_segments("a", 0) == []
    assert eng.find_nearest_segments("a", -3) == []


def test_source_link_validation_and_doi_regex() -> None:
    assert (
        SourceLink.from_dict(
            {"kind": "url", "href": "javascript:alert(1)", "text": "x"}
        ).kind
        == "none"
    )
    assert (
        SourceLink.from_dict(
            {"kind": "bogus", "href": "https://example.org", "text": "x"}
        ).kind
        == "none"
    )
    assert (
        SourceLink.from_dict({"kind": "url", "href": "", "text": "x"}).kind
        == "none"
    )
    assert classify_source('10.1234/abc"def').kind == "citation"
    assert classify_source("10.1234/abc'def").kind == "citation"
    assert classify_source("10.1234/abc<script>").kind == "citation"
    assert classify_source("10.1234/abc\x07def").kind == "citation"
    assert classify_source("10.1234/abc.def").kind == "doi"


def test_sequence_cap_and_fold_alias_collision() -> None:
    with pytest.raises(ValidationError, match="hard cap"):
        Inventory.parse(
            {
                "features": ["Voice"],
                "segments": {"p": {"Voice": "-"}},
                "metadata": {
                    "segment_sequences": {
                        "p": {"Voice": ["+"] * (MAX_SEQUENCE_LEN + 1)}
                    }
                },
            }
        )

    with pytest.raises(ValidationError, match="resolve to the same"):
        Inventory.parse(
            {
                "features": ["DelRel"],
                "segments": {"t": {"DelRel": "+"}},
                "metadata": {
                    "segment_sequences": {
                        "t": {"DelRel": ["-", "+"], "delayed_release": ["+"]}
                    }
                },
            }
        )


def test_phoible_provider_search_limit_and_atomic_ingest() -> None:
    good_index = {
        "version": "PHOIBLE 2.0",
        "inventories": [
            {
                "id": "1",
                "language_name": "TestLang",
                "segment_count": 2,
            }
        ],
        "languages": [{"name": "TestLang"}],
    }
    p = PhoibleProvider(index_table=good_index)
    assert p.search_languages("test", limit=0) == []
    assert p.search_languages("test", limit=-5) == []

    bad_count = {
        "version": "BAD",
        "inventories": [
            {
                "id": "2",
                "language_name": "BadLang",
                "segment_count": "not-an-int",
            }
        ],
        "languages": [{"name": "BadLang"}],
    }
    with pytest.raises(ValueError, match="segment_count"):
        p.load_index_payload(bad_count)
    # Previous state must remain intact after failed ingest.
    assert p.version == "PHOIBLE 2.0"
    assert p.descriptor("1") is not None
    assert p.descriptor("2") is None

    bad_langs = {
        "version": "BAD",
        "inventories": [{"id": "2", "language_name": "BadLang"}],
        "languages": "not-a-list",
    }
    with pytest.raises(ValueError, match="languages"):
        p.load_index_payload(bad_langs)
    assert p.descriptor("1") is not None


def test_materialize_phoible_rejects_nfc_nfd_sequence_collision() -> None:
    class _CollidingProvider(PhoibleProvider):
        def generate(self, inventory_id: str) -> GeneratedInventory:
            return GeneratedInventory(
                features=("Nasal",),
                segments={"\u00e3": {"Nasal": "+"}},
                segment_sequences={
                    "\u00e3": {"Nasal": ("+", "-")},
                    "a\u0303": {"Nasal": ("-", "+")},
                },
                segment_secondary={},
                unresolved=(),
                warnings=(),
            )

    p = _CollidingProvider(
        index_table={
            "version": "PHOIBLE 2.0",
            "inventories": [{"id": "1", "language_name": "Colliding"}],
            "languages": [{"name": "Colliding"}],
        }
    )
    with pytest.raises(ValueError, match="collide"):
        materialize_phoible_inventory(p, "1")


def test_grid_duplicate_segments_and_oob_selection() -> None:
    with pytest.raises(ValueError, match="Duplicate segment"):
        grid_to_inventory(
            name="dup",
            features=["F"],
            segments=["a", "a"],
            cells=[["+", "-"]],
        )

    assert (
        classify_selection([(-1, 0), (5, 0), (0, 5)], 3, 3).kind
        is SELECTION_SHAPE_EMPTY
    )
    shape = classify_selection([(1, 1), (99, 99)], 3, 3)
    assert shape.kind is SELECTION_SHAPE_SINGLE_CELL
    assert (shape.row, shape.column) == (1, 1)


def test_layout_scaled_handle_and_partition_sentinels() -> None:
    assert scaled_handle_w(math.inf) == 4
    assert scaled_handle_w(-math.inf) == 4
    assert scaled_handle_w(math.nan) == 4
    assert scaled_handle_w(2.0) == 8

    # Huge heights beyond the old 10**12 hardcoded inf must still partition.
    huge = [10**13, 10**13, 10**13, 10**13]
    res = _optimal_contiguous_partition(huge, 2)
    assert res is not None
    max_h, assignment, col_heights = res
    assert max_h == 2 * 10**13
    assert assignment == [0, 0, 1, 1]
    assert col_heights == [2 * 10**13, 2 * 10**13]


def test_summarize_segment_selection_calls_feature_categories_once() -> None:
    inv = Inventory.parse(
        {
            "features": ["F", "G"],
            "segments": {
                "a": {"F": "+", "G": "+"},
                "b": {"F": "+", "G": "-"},
            },
        }
    )
    eng = FeatureEngine(inv)
    orig = eng.feature_categories
    calls = 0

    def counting(segs: list[str]):  # type: ignore[no-untyped-def]
        nonlocal calls
        calls += 1
        return orig(segs)

    with patch.object(eng, "feature_categories", side_effect=counting):
        summarize_segment_selection(eng, ["a", "b"])
    assert calls == 1
