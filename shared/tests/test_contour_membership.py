"""Formal (substance-free) membership for contour segments.

A genuinely multi-phase segment reaches several class specifications
across its phases. The engine answers membership as the QUANTIFIED
relations over those phases (existential / universal) read straight off
the tiers, and never by electing a "characteristic" phase to label the
segment by. These assertions name only quantifiers and specs, never a
privileged onset or offset, which is how they stay inside the
substance-free commitment (Bale & Reiss 2018; Reiss 2021).

The display grouper's provisional ``Contour Consonants`` tag (now
RETIRED; multi-membership replaced it) was a presentation-only
convention: these tests keep asserting it never leaks into the
engine's membership relations, which answer from the tiers.
"""

from __future__ import annotations

from phonology_shared.data.inventory import Inventory
from phonology_shared.data.tiers import (
    Attrs,
    align,
    member_exists,
    member_forall,
)
from phonology_shared.editor.phoible_features import partition_tiers
from phonology_shared.theory.feature_engine import FeatureEngine

# Class specs as bare feature bundles (no phase named anywhere).
_STOP = {"consonantal": "+", "sonorant": "-", "continuant": "-"}
_NASAL = {"sonorant": "+", "nasal": "+"}


def _quantified(tiers: dict[str, tuple[str, ...]], spec: dict[str, str]):
    """Return ``(exists, forall)`` for ``spec`` over ``tiers``."""
    attrs = Attrs(sorted(set(tiers) | set(spec)))
    alignment = align(attrs, tiers)
    return (
        member_exists(attrs, tiers, alignment, spec),
        member_forall(tiers, spec),
    )


def test_prenasalized_stop_is_existentially_stop_and_nasal_never_forall():
    """``mb`` reaches an oral-stop specification in one phase and a nasal
    specification in another. It is existentially a stop, existentially a
    nasal, and universally NEITHER: no single label is faithful, and the
    set theory refuses to pick one."""
    mb = {
        "consonantal": ("+",),
        "sonorant": ("+", "-"),
        "continuant": ("-",),
        "nasal": ("+", "-"),
    }
    stop_exists, stop_forall = _quantified(mb, _STOP)
    nasal_exists, nasal_forall = _quantified(mb, _NASAL)
    assert stop_exists is True
    assert nasal_exists is True
    assert stop_forall is False
    assert nasal_forall is False


def test_falling_diphthong_is_existentially_syllabic_and_not_never_forall():
    """A falling diphthong glides from ``[+syllabic]`` to
    ``[-syllabic]``: existentially syllabic, existentially non-syllabic,
    universally neither. Same one rule as the prenasalized stop, no
    onset/offset split."""
    diph = {
        "syllabic": ("+", "-"),
        "consonantal": ("-",),
        "high": ("-", "+"),
    }
    syll_plus_exists, syll_plus_forall = _quantified(diph, {"syllabic": "+"})
    syll_minus_exists, syll_minus_forall = _quantified(diph, {"syllabic": "-"})
    assert syll_plus_exists is True
    assert syll_minus_exists is True
    assert syll_plus_forall is False
    assert syll_minus_forall is False


def test_secondary_articulations_stay_single_phase():
    """``kʷ`` / ``kʲ`` / ``lʲ`` carry a lone PLACE-feature comma the
    source composed from a base plus a diacritic; it is not a timeline.
    ``partition_tiers`` creates no genuine contour and resolves the
    feature to the source's stated (last) value, so the segment stays
    single-phase and a query does not see a spurious base polarity."""
    # kʷ: labialized velar stop (labial -,+ is the only comma)
    primary, genuine = partition_tiers(
        {"Consonantal": ("+",), "Dorsal": ("+",), "Labial": ("-", "+")}
    )
    assert genuine == {}, genuine
    assert primary["Labial"] == "+"  # the ʷ articulation, not the base
    # kʲ / lʲ: palatalization writes a lone Dorsal comma
    for base in ("Consonantal", "Approximant"):
        _p, g = partition_tiers({base: ("+",), "Dorsal": ("-", "+")})
        assert g == {}, (base, g)


def test_prenasalized_stop_keeps_the_manner_comma_multiphase():
    """The SAME row that leaves ``kʷ`` single-phase keeps ``mb`` multi-
    phase, because its comma is on manner features (nasal / sonorant),
    which the source uses for a genuine temporal contour."""
    _primary, genuine = partition_tiers(
        {
            "Consonantal": ("+",),
            "Sonorant": ("+", "-"),
            "Continuant": ("-",),
            "Nasal": ("+", "-"),
        }
    )
    assert set(genuine) == {"Sonorant", "Nasal"}


def _mb_inventory() -> Inventory:
    feats = ["Consonantal", "Sonorant", "Continuant", "Nasal", "Syllabic"]
    segs = {
        "mb": {
            "Consonantal": "+",
            "Sonorant": "+",
            "Continuant": "-",
            "Nasal": "+",
            "Syllabic": "-",
        },
        "b": {
            "Consonantal": "+",
            "Sonorant": "-",
            "Continuant": "-",
            "Nasal": "-",
            "Syllabic": "-",
        },
        "m": {
            "Consonantal": "+",
            "Sonorant": "+",
            "Continuant": "-",
            "Nasal": "+",
            "Syllabic": "-",
        },
        "a": {
            "Consonantal": "-",
            "Sonorant": "+",
            "Continuant": "+",
            "Nasal": "-",
            "Syllabic": "+",
        },
    }
    return Inventory.from_grid(
        name="t",
        features=feats,
        segments=segs,
        metadata={
            "segment_sequences": {
                "mb": {"Sonorant": ["+", "-"], "Nasal": ["+", "-"]}
            }
        },
    )


def test_display_multiset_does_not_leak_into_engine_membership():
    """The display grouper renders ``mb`` in Nasals AND Plosives (its
    multi-membership), but that is presentation: the engine's ∃ query
    still returns ``mb`` for both the nasal closure and the oral release,
    answered from the tiers, never from a group list."""
    eng = FeatureEngine(_mb_inventory())
    groups = eng.grouped_segments
    assert "mb" in groups.get("Nasals", [])
    assert "mb" in groups.get("Plosives", [])
    # the provisional "Contour Consonants" tag is retired: multi-
    # membership replaced it, so no such group survives.
    assert "Contour Consonants" not in groups
    # ∃ over the tiers: mb reaches +nasal (closure) AND -sonorant (oral
    # release); both queries return it, computed from the tiers, never
    # from the display grouping.
    assert "mb" in eng.find_segments({"Nasal": "+"})
    assert "mb" in eng.find_segments({"Continuant": "-"})
    assert "mb" in eng.find_segments({"Sonorant": "-"})


def test_prenasalized_affricate_reaches_the_multiset_despite_collapse():
    """A prenasalized affricate must render in Affricates AND Nasals no
    matter which phase the source's COLLAPSE convention kept. Here the
    collapsed bundle carries the obstruent values (``Sonorant=-``,
    ``Nasal=-``); only the tiers know about the nasal onset. The old
    Stage 1 gated affricates on the collapsed ``sonorant``, so exactly
    this segment was swallowed into bare Affricates and never reached
    Nasals: membership decided by a collapse convention instead of the
    tiers (the PHOIBLE glyphs ``d-ʒɾ`` / ``kʟ͓̥ʼ`` hit this live, with
    tap / lateral releases). Routing now reads ``reached_classes``
    only."""
    feats = [
        "Consonantal",
        "Sonorant",
        "Continuant",
        "Nasal",
        "DelRel",
        "Syllabic",
    ]
    segs = {
        "ndz": {
            "Consonantal": "+",
            "Sonorant": "-",  # collapse kept the OBSTRUENT phase
            "Continuant": "-",
            "Nasal": "-",
            "DelRel": "+",
            "Syllabic": "-",
        },
        "n": {
            "Consonantal": "+",
            "Sonorant": "+",
            "Continuant": "-",
            "Nasal": "+",
            "DelRel": "-",
            "Syllabic": "-",
        },
        "a": {
            "Consonantal": "-",
            "Sonorant": "+",
            "Continuant": "+",
            "Nasal": "-",
            "DelRel": "-",
            "Syllabic": "+",
        },
    }
    inv = Inventory.from_grid(
        name="t",
        features=feats,
        segments=segs,
        metadata={
            "segment_sequences": {
                "ndz": {
                    "Sonorant": ["+", "-"],
                    "Nasal": ["+", "-"],
                    "Continuant": ["-", "-"],
                }
            }
        },
    )
    groups = FeatureEngine(inv).grouped_segments
    assert "ndz" in groups.get("Affricates", [])
    assert "ndz" in groups.get("Nasals", [])
    # The affricate's own closure / release structure is subsumed by
    # Affricates, not scattered.
    assert "ndz" not in groups.get("Plosives", [])


def test_rising_diphthong_routes_to_vowels_not_semivowels():
    """Rising diphthongs and triphthongs have a ``[+syllabic,
    -consonantal]`` phase even when their collapsed bundle keeps the
    initial glide's ``[-syllabic]``. They must route to ``Vowels``,
    never ``Semivowels``, while syllabic consonants
    (``[+syllabic, +consonantal]``) remain consonants."""
    feats = [
        "Consonantal",
        "Sonorant",
        "Continuant",
        "Nasal",
        "DelRel",
        "Syllabic",
        "Approximant",
    ]
    segs = {
        "i̯a": {
            "Consonantal": "-",
            "Sonorant": "+",
            "Continuant": "+",
            "Nasal": "-",
            "DelRel": "-",
            "Syllabic": "-",  # collapse kept the glide onset
            "Approximant": "+",
        },
        "i̯ai̯": {
            "Consonantal": "-",
            "Sonorant": "+",
            "Continuant": "+",
            "Nasal": "-",
            "DelRel": "-",
            "Syllabic": "-",  # collapse kept the glide onset
            "Approximant": "+",
        },
        "m̩": {
            "Consonantal": "+",
            "Sonorant": "+",
            "Continuant": "-",
            "Nasal": "+",
            "DelRel": "-",
            "Syllabic": "+",
            "Approximant": "-",
        },
        "n̩dʒ": {
            "Consonantal": "+",
            "Sonorant": "+",
            "Continuant": "-",
            "Nasal": "+",
            "DelRel": "+",
            "Syllabic": "+",
            "Approximant": "-",
        },
        "j": {
            "Consonantal": "-",
            "Sonorant": "+",
            "Continuant": "+",
            "Nasal": "-",
            "DelRel": "-",
            "Syllabic": "-",
            "Approximant": "+",
        },
        "a": {
            "Consonantal": "-",
            "Sonorant": "+",
            "Continuant": "+",
            "Nasal": "-",
            "DelRel": "-",
            "Syllabic": "+",
            "Approximant": "+",
        },
    }
    inv = Inventory.from_grid(
        name="t",
        features=feats,
        segments=segs,
        metadata={
            "segment_sequences": {
                "i̯a": {"Syllabic": ["-", "+"]},
                "i̯ai̯": {"Syllabic": ["-", "+", "-"]},
                "n̩dʒ": {
                    "Syllabic": ["+", "-"],
                    "Sonorant": ["+", "-"],
                    "Nasal": ["+", "-"],
                },
            }
        },
    )
    groups = FeatureEngine(inv).grouped_segments
    assert "i̯a" in groups.get("Vowels", [])
    assert "i̯a" not in groups.get("Semivowels", [])
    assert "i̯ai̯" in groups.get("Vowels", [])
    assert "i̯ai̯" not in groups.get("Semivowels", [])
    assert "j" in groups.get("Semivowels", [])
    assert "m̩" in groups.get("Nasals", [])
    assert "m̩" not in groups.get("Vowels", [])
    assert "n̩dʒ" not in groups.get("Vowels", [])
    assert "n̩dʒ" in groups.get("Nasals", [])
    assert "n̩dʒ" in groups.get("Affricates", [])
