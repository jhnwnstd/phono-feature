"""Bridge-boundary input validation tests.

``web/api.py`` is the only place untrusted JS-supplied data enters
Python. Before this pass the bridge passed inputs straight through
to the engine, which raised bare ``KeyError`` / ``ValueError`` /
``TypeError``; those exceptions propagated through ``callBridge``
into JS as unhandled runtime errors with no statusbar feedback.

These tests pin the new contract: every public bridge function
either accepts a valid input (no change) or raises
:py:class:`ValidationError` with a message naming the offending
value. The ``@_translate_engine_errors`` decorator is the safety
net for any path the per-function validators miss.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from phonology_shared.data import (
    Inventory,
    ValidationError,
)
from phonology_shared.data.limits import MAX_CONSONANTS, MAX_VOWELS
from phonology_shared.theory import FeatureEngine
from phonology_web import api as bridge

REPO_ROOT = Path(__file__).resolve().parents[2]
HAYES = str(REPO_ROOT / "desktop" / "inventories" / "hayes_features.json")


@pytest.fixture(autouse=True)
def _loaded_engine() -> None:
    """Every test runs with the Hayes inventory loaded into the
    bridge's module-level engine. The fixture restores the prior
    state on teardown so tests don't leak the engine reference.
    """
    inv = Inventory.load(HAYES)
    bridge._engine = FeatureEngine(inv)
    bridge._inventory_name = inv.name or "hayes"
    yield
    bridge._engine = None
    bridge._inventory_name = ""


# ----- F1: per-function validators --------------------------------


def test_analyze_segments_rejects_unknown_segment() -> None:
    """A segment label not in the active inventory must come back
    as ``ValidationError`` (not raw ``KeyError`` from the engine).
    Reproduces the stale-selection-after-inventory-swap scenario:
    the JS still holds a reference to a segment that no longer
    exists; without this guard the bridge crashes.
    """
    with pytest.raises(ValidationError) as ex:
        bridge.analyze_segments(["nosuch_segment_xyz"])
    assert "nosuch_segment_xyz" in " ".join(ex.value.issues)


def test_analyze_segments_rejects_non_string_input() -> None:
    """Non-string element (None, int, dict) must be rejected; the
    engine's segment dict is keyed on str and would otherwise raise
    a less helpful ``TypeError`` from the lookup.
    """
    with pytest.raises(ValidationError):
        bridge.analyze_segments([None])  # type: ignore[list-item]


def test_analyze_segments_accepts_known_segments() -> None:
    """Sanity: real segments still produce a valid analysis payload."""
    result = bridge.analyze_segments(["p"])
    assert "analysis_tabs" in result
    assert "segment_states" in result
    # Sparse segment-state contract: the baseline travels alongside the
    # map so JS can resolve absent segments.
    assert "default_segment_state" in result


def test_analyze_features_rejects_unknown_feature() -> None:
    with pytest.raises(ValidationError) as ex:
        bridge.analyze_features({"NotAFeature": "+"})
    assert "NotAFeature" in " ".join(ex.value.issues)


def test_analyze_features_rejects_invalid_value() -> None:
    """Feature values are tri-valued: ``"+"`` / ``"-"`` / ``"0"``.
    Anything else (a typo, a ``True``, a Unicode quote) must come
    back as ``ValidationError`` before reaching the engine.
    """
    inv = Inventory.load(HAYES)
    feat = next(iter(inv.features))
    with pytest.raises(ValidationError) as ex:
        bridge.analyze_features({feat: "yes"})
    issues = " ".join(ex.value.issues)
    assert "yes" in issues


def test_analyze_features_accepts_valid_spec() -> None:
    inv = Inventory.load(HAYES)
    feat = next(iter(inv.features))
    result = bridge.analyze_features({feat: "+"})
    assert "analysis_tabs" in result


def test_project_mode_switch_rejects_typo_mode_string() -> None:
    """``Mode(...)`` raises ``ValueError`` on a typo (``"seg-to-feat"``
    with hyphens, wrong case, etc.); the decorator translates that
    to ``ValidationError``.
    """
    with pytest.raises(ValidationError):
        bridge.project_mode_switch("seg_to_feat", "seg-to-feat", [], {})


def test_set_active_theme_rejects_unknown() -> None:
    with pytest.raises(ValidationError) as ex:
        bridge.set_active_theme("blue")
    assert "blue" in " ".join(ex.value.issues)


def test_set_active_theme_accepts_light_and_dark() -> None:
    bridge.set_active_theme("light")
    bridge.set_active_theme("dark")
    # No exception; reset for any downstream test.
    bridge.set_active_theme("light")


def test_set_active_palette_mode_rejects_unknown() -> None:
    with pytest.raises(ValidationError) as ex:
        bridge.set_active_palette_mode("rainbow")
    assert "rainbow" in " ".join(ex.value.issues)


def test_set_active_palette_mode_accepts_standard_and_colorblind() -> None:
    bridge.set_active_palette_mode("standard")
    bridge.set_active_palette_mode("colorblind")
    bridge.set_active_palette_mode("standard")


# ----- F5: decorator catches engine errors as a safety net -------


def test_translate_engine_errors_converts_keyerror() -> None:
    """A bridge function that hits a ``KeyError`` from the engine
    layer (without an explicit per-function validator catching it
    first) still surfaces as ``ValidationError`` thanks to the
    decorator. Uses a small inline function to exercise the
    decorator directly without depending on a specific bridge call's
    internals.
    """

    @bridge._translate_engine_errors
    def raises_keyerror() -> None:
        raise KeyError("X")

    with pytest.raises(ValidationError) as ex:
        raises_keyerror()
    assert "X" in " ".join(ex.value.issues)


def test_translate_engine_errors_passes_validation_error_through() -> None:
    """``ValidationError`` raised inside a wrapped function must
    pass through unchanged (not get re-wrapped). The decorator's
    ``except ValidationError: raise`` short-circuit is what makes
    the explicit per-function validators' messages reach the JS
    caller as written.
    """

    @bridge._translate_engine_errors
    def raises_validation() -> None:
        raise ValidationError(("very specific message",))

    with pytest.raises(ValidationError) as ex:
        raises_validation()
    assert ex.value.issues == ("very specific message",)


# ----- engine-not-loaded path ------------------------------------


def test_require_engine_raises_validation_error_when_unloaded() -> None:
    """``_require_engine()`` previously raised ``RuntimeError`` which
    JS would surface as an opaque error. Now it raises
    ``ValidationError`` so the JS catch path treats it like any
    other bad input.
    """
    bridge._engine = None
    with pytest.raises(ValidationError) as ex:
        bridge._require_engine()
    assert "load" in " ".join(ex.value.issues).lower()


# ----- per-class cap enforcement at the web seams -----------------


def test_cap_status_endpoint_matches_shared_counter() -> None:
    """``inventory_cap_status_for_grid`` is the live-counter bridge
    endpoint; its counts and severity must match the shared
    ``inventory_cap_status`` for the same grid. cells is indexed
    ``cells[feature_index][segment_index]``."""
    from phonology_shared.presentation.mode_logic import (
        inventory_cap_status,
    )

    segments = ["i", "a", "p", "t"]
    features = ["syllabic", "consonantal"]
    # i, a are vowels (syllabic +); p, t are consonants.
    cells = [
        ["+", "+", "0", "0"],  # syllabic row
        ["0", "0", "+", "+"],  # consonantal row
    ]
    out = bridge.inventory_cap_status_for_grid(segments, features, cells)
    assert out["n_vowels"] == 2
    assert out["n_consonants"] == 2
    assert out["n_total"] == 4
    bundles = {
        "i": {"syllabic": "+"},
        "a": {"syllabic": "+"},
        "p": {"consonantal": "+"},
        "t": {"consonantal": "+"},
    }
    ref = inventory_cap_status(bundles)
    assert out["severity"] == ref.severity
    assert out["text"] == ref.text


def test_load_inventory_json_rejects_over_vowel_cap() -> None:
    """The web JSON-load seam enforces the per-class vowel cap (the
    same enforce_class_caps the desktop load and grid-commit paths
    call), so an over-vowel file is refused before the engine swaps
    in."""
    n = MAX_VOWELS + 1
    payload = {
        "features": ["syllabic"],
        "segments": {f"v{i}": {"syllabic": "+"} for i in range(n)},
    }
    with pytest.raises(ValidationError) as ex:
        bridge.load_inventory_json(json.dumps(payload), "over-vowels")
    assert "vowel" in " ".join(ex.value.issues).lower()


def test_load_inventory_json_rejects_over_consonant_cap() -> None:
    """Same seam, consonant side: an over-consonant file is refused."""
    n = MAX_CONSONANTS + 1
    plosive = {
        "consonantal": "+",
        "continuant": "-",
        "sonorant": "-",
        "nasal": "-",
        "delrel": "-",
    }
    payload = {
        "features": list(plosive),
        "segments": {f"c{i}": dict(plosive) for i in range(n)},
    }
    with pytest.raises(ValidationError) as ex:
        bridge.load_inventory_json(json.dumps(payload), "over-cons")
    assert "consonant" in " ".join(ex.value.issues).lower()


def test_analyze_features_cache_is_order_independent() -> None:
    payload = {
        "features": ["Voice", "Nasal"],
        "segments": {
            "p": {"Voice": "-", "Nasal": "-"},
            "b": {"Voice": "+", "Nasal": "-"},
            "m": {"Voice": "+", "Nasal": "+"},
        },
    }
    bridge.load_inventory_json(json.dumps(payload), "cache-order")
    bridge._analyze_features_cached.cache_clear()
    res1 = bridge.analyze_features({"Voice": "+", "Nasal": "-"})
    res2 = bridge.analyze_features({"Nasal": "-", "Voice": "+"})
    assert res1 == res2
    info = bridge._analyze_features_cached.cache_info()
    assert info.hits == 1
    assert info.currsize == 1


def test_inventory_cap_status_for_grid_rejects_ragged_cells() -> None:
    with pytest.raises(ValidationError, match="expected 2"):
        bridge.inventory_cap_status_for_grid(["p", "t"], ["f1", "f2"], [["+"]])
    with pytest.raises(ValidationError, match="row 1 has 1 columns"):
        bridge.inventory_cap_status_for_grid(
            ["p", "t"], ["f1", "f2"], [["+", "-"], ["+"]]
        )


def test_commit_inventory_from_grid_rejects_ragged_cells() -> None:
    with pytest.raises(ValidationError, match="commit_inventory_from_grid"):
        bridge.commit_inventory_from_grid(
            "ragged", ["f1", "f2"], ["p", "t"], [["+", "-"]]
        )


def test_load_inventory_json_groups_segments_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from phonology_shared.theory import feature_engine as fe_mod

    orig = fe_mod.group_segments
    calls = 0

    def counting_group_segments(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        return orig(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(fe_mod, "group_segments", counting_group_segments)
    text = Path(HAYES).read_text(encoding="utf-8-sig")
    bridge.load_inventory_json(text, "hayes")
    assert calls == 1


def test_json_for_script_escapes_closing_tag() -> None:
    import importlib.util

    build_py = REPO_ROOT / "web" / "scripts" / "build.py"
    spec = importlib.util.spec_from_file_location("web_build", build_py)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out = mod._json_for_script({"x": "</script><!--"})
    assert "</script>" not in out
    assert "<" not in out
    assert json.loads(out) == {"x": "</script><!--"}


def test_last_error_issues_returns_and_clears_validation_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    err = ValidationError(("issue one", "issue two"))
    monkeypatch.setattr(sys, "last_exc", err, raising=False)
    assert bridge.last_error_issues() == ["issue one", "issue two"]
    assert bridge.last_error_issues() == []

    monkeypatch.setattr(sys, "last_exc", ValueError("nope"), raising=False)
    assert bridge.last_error_issues() == []


@pytest.mark.parametrize(
    "bad_rows",
    [-3, 0, True, False, 1.5, float("nan"), float("inf")],
)
def test_analyze_segments_rejects_invalid_rows_per_column(
    bad_rows: object,
) -> None:
    with pytest.raises(ValidationError, match="rows_per_column"):
        bridge.analyze_segments(["p"], bad_rows)  # type: ignore[arg-type]


def test_bridge_none_args_raise_validation_error() -> None:
    cases: list[tuple[str, tuple[object, ...]]] = [
        ("load_inventory_json", (None,)),
        ("load_inventory_json_status_only", (None,)),
        ("preview_provider_features", ("PanPhon", None)),
        ("phoible_load_data", (None,)),
        ("phoible_search_languages", ("en", None)),
        ("phoible_list_inventories", (None,)),
        ("create_new_inventory", (None, "p", "Voice")),
        ("create_new_inventory", ("n", None, "Voice")),
        ("create_new_inventory", ("n", "p", None)),
        ("validate_segment_label", (None, [])),
        ("validate_segment_label", ("p", None)),
        ("validate_feature_label", (None, [])),
        ("validate_feature_label", ("f", None)),
        ("get_mode_status_text", (None,)),
        ("plan_segment_layout", (None, [], [], 100, 100, None, 40)),
        ("best_segment_n_cols_for_groups", (None, 4)),
        ("best_segment_n_cols_for_groups", ([3], None)),
        ("validation_report_html", (None,)),
    ]
    for name, args in cases:
        with pytest.raises(ValidationError):
            getattr(bridge, name)(*args)


def test_commit_inventory_from_grid_updates_contour_metadata() -> None:
    raw = {
        "name": "contour-test",
        "features": ["syllabic", "high"],
        "segments": {
            "aɪ̯": {"syllabic": "+", "high": "-"},
            "p": {"syllabic": "-", "high": "0"},
        },
        "metadata": {
            "segment_sequences": {"aɪ̯": {"high": ["-", "+"]}},
            "segment_secondary": {"aɪ̯": {"high": "+"}},
        },
    }
    inv = Inventory.parse(raw)
    bridge._engine = FeatureEngine(inv)
    bridge._inventory_name = inv.name
    grid = bridge.get_grid_state()
    assert grid["metadata"]["segment_sequences"] == {
        "aɪ̯": {"high": ["-", "+"]}
    }
    assert grid["metadata"]["segment_secondary"] == {"aɪ̯": {"high": "+"}}

    new_segments = ["aj", "p"]
    new_meta = {
        "segment_sequences": {"aj": {"high": ["-", "+"]}},
        "segment_secondary": {"aj": {"high": "+"}},
    }
    bridge.commit_inventory_from_grid(
        grid["name"],
        grid["features"],
        new_segments,
        grid["cells"],
        grid["source"],
        new_meta,
    )
    assert bridge._engine.inventory.metadata["segment_sequences"] == {
        "aj": {"high": ("-", "+")}
    }
    assert "aɪ̯" not in bridge._engine.inventory.metadata["segment_secondary"]
    assert (
        bridge._engine.inventory.metadata["segment_secondary"]["aj"]["high"]
        == "+"
    )
