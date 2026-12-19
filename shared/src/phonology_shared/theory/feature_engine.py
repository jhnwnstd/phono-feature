# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Phonological segment and feature engine.

Holds one validated :py:class:`Inventory` and answers analytical
queries on it: feature lookups, natural classes, contrast checks,
segment distances. GUI-free.

The engine takes the inventory in its constructor. There is no empty
state to defend against, and there is no in-place ``load``. Replacing
the inventory means constructing a new engine. The contract gain,
``self._inventory`` and its derived caches are written exactly once, so
the "cache stale relative to inventory" class of bug is structurally
impossible.

Cache strategy: cheap caches (the +/-/0 segment-sets used by the
analysis pane on every selection) build eagerly in ``__init__``.
Expensive caches that not every consumer pays for (the value-tuple
table feeding :py:meth:`segment_distance`) build lazily via
:py:func:`functools.cached_property`.
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from functools import cached_property
from types import MappingProxyType
from typing import Any, Literal

from phonology_shared.chart.consonants import group_segments
from phonology_shared.data.inventory import (
    VALID_VALUES,
    Inventory,
    normalize_feature_key,
)

_log = logging.getLogger(__name__)

# Singleton read-only empty mapping shared across the universal-class
# and no-spec-found return paths. Module-level so every empty result
# is the same object; callers cannot mutate it, and there is no
# per-call allocation.
_EMPTY_BUNDLE: Mapping[str, str] = MappingProxyType({})

_BUNDLE_CACHE_MAXSIZE = 512
_DEFAULT_MAX_BUNDLE_NODES = 200_000


class MatchMode(StrEnum):
    """How feature-bundle requests are evaluated against segments.

    ``STRICT`` (the historical default and the one the desktop and
    web FEAT pane currently uses): a segment matches a requested
    ``+``/``-`` only when its own feature value is that explicit
    value. ``"0"`` is its OWN value. A request of ``+`` does not
    match a segment whose feature is ``"0"``, and a request of
    ``"0"`` returns only segments whose feature is unspecified.
    This is the round-trip semantics
    :py:meth:`FeatureEngine.find_all_minimal_bundles` relies on: any
    bundle the engine returns, typed into the feat pane, yields
    exactly the input set.

    ``WILDCARD`` (surfaced to users as underspecified matching): a
    segment matches a requested ``+``/``-`` unless it is EXCLUSIVELY
    the opposite explicit polarity. ``"0"`` on a segment is compatible
    with either polarity, and a contour segment that reaches both
    polarities is excluded by neither request (it carries the wanted
    value in some phase). Both the matcher and the bundle search read
    the same exclusive sets, so an emitted bundle matches exactly what
    the search believed it matched. A request of ``"0"`` carries no
    constraint at all: wildcard mode reads it as "don't care about
    this feature," not "show me unspecified segments." Users who want
    the latter stay in strict mode.

    The two modes share the same membership data
    (:py:attr:`FeatureEngine.plus_segs` / ``minus_segs`` /
    ``spec_segs``); only the lookup arithmetic differs. Wildcard mode
    is opt-in everywhere: every engine method's ``mode`` keyword
    defaults to ``MatchMode.STRICT``, and the payload returned to
    renderers carries a ``matching_mode`` field so strict and wildcard
    results can never be confused at the UI layer.
    """

    STRICT = "strict"
    WILDCARD = "wildcard"


class FeatureCategory(StrEnum):
    """Semantic classification of one feature against a selected set.

    The seven categories capture every possible mix of ``+``/``-``/``'0'``
    the selection REACHES, read from the tier-true membership caches
    (a contour segment reaches both polarities of a feature its
    phases disagree on). They are the single source of truth for what
    "shared" and "contrastive" mean in the readout:

    * ``ALL_PLUS`` / ``ALL_MINUS``: every selected segment reaches
      the explicit value and none reaches its opposite. The feature
      contributes to a STRICT minimal specification.
    * ``ALL_ZERO``: every selected segment is ``'0'``. The feature
      carries no information about the selection; it cannot
      contribute to any spec.
    * ``EXPLICIT_CONFLICT``: the selection reaches BOTH explicit
      polarities and none of it is ``'0'``: different segments split
      between ``'+'`` and ``'-'``, or a single contour segment's own
      value sequence carries both. Cannot contribute to a shared
      spec; the readout renders it as ``±``.
    * ``UNDERSPEC_PLUS`` / ``UNDERSPEC_MINUS``: some selected
      segments have the explicit value, the rest are ``'0'``. The
      feature could contribute to an underspec-tolerant spec but
      NOT to a strict spec (which requires every member to have the
      explicit value). The analysis pane surfaces this as shared
      under underspecification.
    * ``UNDERSPEC_CONFLICT``: ``+``, ``-``, and ``'0'`` all appear.
      The conflict cannot be erased by underspecification: any
      strict-and-underspec spec including this feature would
      contradict at least one selected segment. The feature is
      contrastive AND involves underspecification; UI may render
      it distinctly from ``EXPLICIT_CONFLICT``.

    Strict natural-class detection (the contract the round-trip
    invariant rests on) draws its bundle candidates from the same
    tier-true subset tests: every ``(feature, value)`` pair the whole
    selection reaches. A feature the selection contours on classifies
    ``EXPLICIT_CONFLICT`` here yet still contributes BOTH pairs to the
    search (each round-trips on its own); only a pair some member
    fails is never a candidate, which is what keeps every spec the
    engine LISTS round-tripping exactly through
    :py:meth:`find_segments`.
    """

    ALL_PLUS = "all_plus"
    ALL_MINUS = "all_minus"
    ALL_ZERO = "all_zero"
    EXPLICIT_CONFLICT = "explicit_conflict"
    UNDERSPEC_PLUS = "underspec_plus"
    UNDERSPEC_MINUS = "underspec_minus"
    UNDERSPEC_CONFLICT = "underspec_conflict"


CompletionStatus = Literal[
    "already_natural_class",
    "one_minimal_completion",
    "multiple_minimal_completions",
]


@dataclass(frozen=True, slots=True)
class NaturalClassCompletion:
    """Result of :py:meth:`FeatureEngine.complete_to_minimal_natural_class`.

    Two concepts are kept on a hard API boundary so the UI cannot
    mistakenly display one as if it were the other:

    * **Concept A, definition of the selected set.** Applies when
      ``S`` is already a strict natural class. Carried in
      :py:attr:`selected_minimal_bundles`: the minimal feature
      bundle(s) ``B`` such that ``find_segments(B) == S``.
    * **Concept B, completion of the selected set.** Applies when
      ``S`` is NOT a strict natural class. Carried in
      :py:attr:`additions`: the smallest addition set(s) ``A`` such
      that ``S ∪ A`` is a strict natural class.

    The dataclass deliberately does NOT carry the minimal bundles
    of the completed class ``S ∪ A``. Computing them is an
    exponential-worst-case hitting-set search and is unused on the
    not-a-natural-class verdict path. Callers that genuinely need
    those bundles can recover them with
    :py:meth:`FeatureEngine.find_all_minimal_bundles` on
    ``selected + list(additions[i])``.

    :py:attr:`status` discriminates the three outcomes:

    * ``"already_natural_class"``: only
      :py:attr:`selected_minimal_bundles` is populated;
      :py:attr:`additions` is empty.
    * ``"one_minimal_completion"``: :py:attr:`additions` has one
      element (the unique minimum addition set);
      :py:attr:`selected_minimal_bundles` is empty.
    * ``"multiple_minimal_completions"``: reserved. Under strict
      bundle semantics the minimum addition set is provably unique
      (see the algorithm docstring), so the present solver never
      emits this status. The value stays on the Literal and the
      outer-tuple shape on :py:attr:`additions` stays general so a
      future, more permissive solver could populate multiple
      distinct minimum addition sets without a breaking change.

    The universal class (whole inventory, empty bundle) is always
    a valid containing natural class, so :py:attr:`additions` is
    non-empty whenever the verdict is "No"; the solver never
    fails to find a completion.
    """

    status: CompletionStatus
    selected_minimal_bundles: tuple[Mapping[str, str], ...]
    additions: tuple[tuple[str, ...], ...]


class FeatureEngine:
    """Holds one inventory and answers analytical queries on it.

    Construct with ``FeatureEngine(inventory)`` or, for the common
    load-from-disk path, ``FeatureEngine.from_path(filepath)``.

    **Immutability contract.** Both :py:class:`FeatureEngine` and
    its backing :py:class:`Inventory` are immutable after
    construction. Every expensive derivation
    (``contrastive_features``, ``grouped_segments``,
    ``normalized_segment_feats``, the per-segment value tuples) is a
    :py:func:`functools.cached_property` whose invalidation boundary
    is the constructor itself: there is no edit-inventory-in-place
    path, so caches can never go stale. To replace the inventory,
    construct a new engine. Do not add an in-place edit method
    without also writing the matching cache-clear logic.

    The bridge in ``web/api.py`` rebinds the module-level
    ``_engine`` to a fresh ``FeatureEngine`` on every
    ``load_inventory_json`` call and invalidates its own LRU
    caches via ``_invalidate_analysis_caches``; the desktop
    constructs a new engine per inventory load too.
    """

    def __init__(self, inventory: Inventory) -> None:
        if not isinstance(inventory, Inventory):
            raise TypeError(
                f"FeatureEngine requires an Inventory, "
                f"got {type(inventory).__name__}. "
                f"Use Inventory.parse(raw_dict) or Inventory.load(path) first."
            )
        self._inventory = inventory
        # Per-feature segment-set caches, consumed by
        # :py:meth:`feature_categories` (which in turn drives
        # ``analysis.compute_contrastive`` on every selection change)
        # and by :py:attr:`contrastive_features`.
        self.spec_segs: dict[str, frozenset[str]] = {}
        self.plus_segs: dict[str, frozenset[str]] = {}
        self.minus_segs: dict[str, frozenset[str]] = {}
        # Wildcard-only "exclusively that polarity" indices. A contour
        # segment that is BOTH + and - for a feature (its two phases
        # disagree) is excluded from neither, so wildcard subtraction
        # uses these instead of the full plus/minus sets. For a
        # single-phase inventory plus/minus are disjoint and these
        # equal the full sets, so behaviour is unchanged.
        self._plus_excl: dict[str, frozenset[str]] = {}
        self._minus_excl: dict[str, frozenset[str]] = {}
        self._build_membership_caches()
        _log.debug(
            "engine constructed: %r (%d segments, %d features)",
            inventory.name,
            len(inventory.segments),
            len(inventory.features),
        )
        # Bundle-search memoization. is_natural_class and
        # compute_natural_class both delegate to
        # find_all_minimal_bundles, so calling both on the same input
        # would re-run an exponential-worst-case search. Keyed by
        # ``(frozenset(segments), match_mode)`` because the same
        # selection yields DIFFERENT minimal bundles under strict
        # versus wildcard semantics (wildcard's candidate space is
        # wider, so its minimal bundles are typically shorter). Stored
        # as tuples of MappingProxyType so a caller cannot mutate the
        # cached result and corrupt later queries on the same input.
        self._bundle_cache: OrderedDict[
            tuple[frozenset[str], MatchMode],
            tuple[Mapping[str, str], ...],
        ] = OrderedDict()

    @classmethod
    def from_path(cls, path: str) -> FeatureEngine:
        """Parse a JSON inventory file and return a loaded engine."""
        return cls(Inventory.load(path))

    @property
    def inventory(self) -> Inventory:
        """The currently-loaded validated Inventory."""
        return self._inventory

    @property
    def metadata(self) -> Mapping[str, Any]:
        return self._inventory.metadata

    @property
    def features(self) -> tuple[str, ...]:
        return self._inventory.features

    @property
    def segments(self) -> Mapping[str, Mapping[str, str]]:
        return self._inventory.segments

    def _validate_segment(self, segment: str) -> None:
        if segment not in self.segments:
            raise KeyError(f"Segment '{segment}' not found in inventory")

    def _validate_feature(self, feature: str) -> None:
        if feature not in self.features:
            raise KeyError(f"Feature '{feature}' not found in inventory")

    def _find_segments_unsorted(
        self,
        feature_spec: Mapping[str, str],
        *,
        mode: MatchMode = MatchMode.STRICT,
    ) -> list[str]:
        """Match segments against a feature spec; unsorted result.

        Both modes are membership-set intersections (vertical, not
        per-segment scans):

        STRICT: ``+`` matches only ``plus_segs[f]``, ``-`` matches
        only ``minus_segs[f]``, and a requested ``"0"`` matches
        only ``all - spec_segs[f]`` (segments with the feature
        explicitly absent or ``"0"``). This is the user-typed
        feat→seg query semantics and the round-trip rule
        :py:meth:`find_all_minimal_bundles` relies on.

        WILDCARD: ``+`` excludes only segments that are EXCLUSIVELY
        ``-`` for the feature (``_minus_excl[f]``), ``-`` excludes
        only the exclusively-``+`` ones, and a requested ``"0"`` is a
        no-op. A contour segment that is both ``+`` and ``-`` (its
        phases disagree) is in neither exclusive set, so it survives a
        query for EITHER polarity. That is the point: a diphthong
        gliding into ``[+low]`` must still answer a ``[+low]`` query.
        For single-phase inventories the exclusive sets equal the full
        ``minus_segs`` / ``plus_segs``, so behaviour is unchanged. A
        ``"0"`` on a segment is compatible with either polarity. The
        only thing wildcard rules out is an explicit, non-contour
        opposite. See :py:class:`MatchMode` for the rationale.

        Either way, a fresh call is ``O(F)`` over the spec.
        """
        matched: frozenset[str] = self._all_segments
        if mode is MatchMode.WILDCARD:
            for feature, value in feature_spec.items():
                if value == "+":
                    matched -= self._minus_excl[feature]
                elif value == "-":
                    matched -= self._plus_excl[feature]
                # value == "0" adds no constraint under wildcard. A
                # user who wants the explicit-underspec semantic stays
                # in strict mode.
                if not matched:
                    break
            return list(matched)
        for feature, value in feature_spec.items():
            if value == "+":
                matched &= self.plus_segs[feature]
            elif value == "-":
                matched &= self.minus_segs[feature]
            else:
                # ``'0'`` is its own value, the segments NOT in spec_segs.
                matched -= self.spec_segs[feature]
            if not matched:
                break
        return list(matched)

    def _build_membership_caches(self) -> None:
        """Populate the membership sets in one pass.

        Membership reads each feature's own value sequence
        existentially (see :py:meth:`Inventory.sequences`): a segment
        joins ``[+f]`` when some position values ``f`` as ``+`` and
        ``[-f]`` when some position values it ``-``, so a contour
        segment lands in both and a diphthong that glides ``-low`` ->
        ``+low`` answers either query. The read never aligns phases,
        so it stays faithful for ragged segments where features carry
        different-length sequences. A single-phase segment indexes
        exactly as before. The per-feature ``_plus_excl`` /
        ``_minus_excl`` hold the "exclusively that polarity" segments
        for the wildcard path.
        """
        features = self._inventory.features
        plus: dict[str, set[str]] = {f: set() for f in features}
        minus: dict[str, set[str]] = {f: set() for f in features}
        # Membership is per-feature EXISTENTIAL over the segment's value
        # sequence: a segment is in ``plus[f]`` iff some position values
        # ``f`` as ``+``, in ``minus[f]`` iff some position values it
        # ``-`` (a contour lands in both). This reads each feature's own
        # sequence, so it is faithful for ragged segments too and never
        # needs an alignment. ``"0"`` and absent contribute nothing; keys
        # are folded onto the declared set at parse time, so every key
        # indexes an existing bucket.
        for seg, seqs in self._sequences_raw.items():
            for f, tier in seqs.items():
                if "+" in tier:
                    plus[f].add(seg)
                if "-" in tier:
                    minus[f].add(seg)
        self.plus_segs = {f: frozenset(s) for f, s in plus.items()}
        self.minus_segs = {f: frozenset(s) for f, s in minus.items()}
        # A segment is in ``spec_segs[f]`` iff it is explicitly ``+`` or
        # ``-`` there (not ``"0"`` / absent), i.e. the union of the two
        # polarity sets. Deriving it here drops a per-value set insertion
        # from the hot inner loop above.
        self.spec_segs = {
            f: self.plus_segs[f] | self.minus_segs[f] for f in features
        }
        self._plus_excl = {
            f: self.plus_segs[f] - self.minus_segs[f] for f in features
        }
        self._minus_excl = {
            f: self.minus_segs[f] - self.plus_segs[f] for f in features
        }
        # Universe of segment names, held as a frozenset because the
        # natural-class fast path repeatedly computes
        # ``all_segments - selected_subset`` and would otherwise
        # rebuild a fresh set from the segments mapping each call.
        # Frozen because the inventory (and this universe) never
        # changes after construction.
        self._all_segments: frozenset[str] = frozenset(
            self._inventory.segments
        )

    @cached_property
    def _seg_value_tuples(self) -> dict[str, tuple[tuple[str, ...], ...]]:
        """``seg -> (tier_for_feat0, tier_for_feat1, ...)``.

        Tier-true (reads :py:attr:`_sequences_raw`) so a contour
        segment like diphthong ``/aɪ̯/`` with ``High=('−','+')`` does
        not read as distance 0 from monophthong ``/ɑ/``. Consumed by
        :py:meth:`segment_distance`, :py:meth:`find_nearest_segments`,
        and :py:meth:`get_inventory_stats`.
        """
        features = self._inventory.features
        return {
            seg: tuple(seqs.get(f, ("0",)) for f in features)
            for seg, seqs in self._sequences_raw.items()
        }

    @cached_property
    def contrastive_features(self) -> tuple[str, ...]:
        """Features that take both '+' and '-' in this inventory."""
        return tuple(
            f
            for f in self._inventory.features
            if self.plus_segs[f] and self.minus_segs[f]
        )

    @cached_property
    def active_features(self) -> tuple[str, ...]:
        """Features explicitly specified on at least one segment.
        STRICT-mode filter.

        A feature qualifies when at least one segment is ``+`` or
        ``-``. Features uniformly ``0`` (or unspecified) across every
        segment are dropped because under STRICT matching they can
        never participate in a query: a ``+f`` request returns the
        empty set if no segment is explicitly ``+f``. All-``-``
        features stay, since the inventory does specify a value and
        ``-`` queries still select segments.

        Under WILDCARD matching the inverse holds: a feature with no
        explicit values is still queryable (a ``+f`` request matches
        every segment because nothing contradicts it). Callers that
        need the wildcard-aware list use
        :py:meth:`active_features_for_mode`. This property keeps the
        strict-only semantics so existing consumers (the feature pane,
        the analysis renderer) stay backward-compatible without a mode
        argument.

        Derived from :py:attr:`spec_segs` so the membership caches
        stay the single definition of "explicitly specified", matching
        :py:attr:`contrastive_features`.
        """
        return tuple(f for f in self._inventory.features if self.spec_segs[f])

    def _bundle_cache_get(
        self, key: tuple[frozenset[str], MatchMode]
    ) -> tuple[Mapping[str, str], ...] | None:
        cached = self._bundle_cache.get(key)
        if cached is not None:
            self._bundle_cache.move_to_end(key)
        return cached

    def _bundle_cache_put(
        self,
        key: tuple[frozenset[str], MatchMode],
        value: tuple[Mapping[str, str], ...],
    ) -> None:
        self._bundle_cache[key] = value
        self._bundle_cache.move_to_end(key)
        while len(self._bundle_cache) > _BUNDLE_CACHE_MAXSIZE:
            self._bundle_cache.popitem(last=False)

    def active_features_for_mode(self, mode: MatchMode) -> tuple[str, ...]:
        """Active-feature list appropriate for ``mode``.

        STRICT: identical to :py:attr:`active_features`: the
        all-``0`` filter applies.

        WILDCARD: the full inventory feature roster. Wildcard
        mode lets users query features that are uniformly
        unspecified, so the feature pane must surface them.
        """
        mode = MatchMode(mode)
        if mode is MatchMode.WILDCARD:
            return self._inventory.features
        return self.active_features

    @cached_property
    def grouped_segments(self) -> dict[str, list[str]]:
        """Display-grouped segments (Plosives, Fricatives, ...).

        Lives on the engine so the cache is tied to engine identity.
        Callers do not have to remember to invalidate when swapping
        inventories; they swap engines instead. Passes the engine's
        cached normalized bundles so the inventory is normalized
        exactly once per engine, not once per grouping.
        """
        return group_segments(
            self._inventory.segments,
            normalized=self.normalized_segment_feats,
            sequences=self._sequences_by_seg,
        )

    @cached_property
    def _sequences_raw(self) -> dict[str, dict[str, tuple[str, ...]]]:
        """ONE :py:meth:`Inventory.sequences` sweep for the whole
        inventory, keyed by segment with the inventory's DECLARED
        feature names. Shared by the membership caches and
        :py:attr:`_sequences_by_seg` so the per-segment singleton-tuple
        bundles are built once per engine, not once per consumer (the
        two used to sweep independently, doubling the hottest
        allocation on the inventory-switch path)."""
        sequences = self._inventory.sequences
        return {seg: sequences(seg) for seg in self._inventory.segments}

    @cached_property
    def _sequences_by_seg(self) -> dict[str, dict[str, tuple[str, ...]]]:
        """Per-segment value SEQUENCES keyed by canonical feature names.

        The grouper reads each feature's set of values across a
        segment (:py:func:`group_segments`' existential affricate rule
        and coarse-class membership) from these, in the same
        lowercase-short-code namespace as
        :py:attr:`normalized_segment_feats`. A non-contour feature is a
        length-1 sequence, so the common case is a bundle of singletons;
        only contour segments carry longer ones. A rekeyed VIEW of
        :py:attr:`_sequences_raw` (tier tuples shared, never copied),
        so grouping stays consistent with
        :py:meth:`_build_membership_caches` by construction: both read
        the one sweep."""
        segments = self._inventory.segments
        canonical = {
            key: normalize_feature_key(key)
            for key in {k for bundle in segments.values() for k in bundle}
        }
        raw = self._sequences_raw
        out: dict[str, dict[str, tuple[str, ...]]] = {}
        for seg in segments:
            out[seg] = {
                canonical.get(f, normalize_feature_key(f)): tier
                for f, tier in raw[seg].items()
            }
        return out

    @cached_property
    def normalized_segment_feats(self) -> dict[str, dict[str, str]]:
        """Per-segment feature bundles with names normalized to the
        engine's canonical keys. Same lifetime and invalidation story
        as :py:attr:`grouped_segments`.

        The inventory is parse-validated, so no two raw feature keys
        fold to one canonical (:py:meth:`Inventory.parse` raises
        :py:class:`AliasCollisionError` otherwise). That lets us fold
        each DISTINCT key once and reuse the mapping across every
        segment, rather than re-folding and re-running the per-bundle
        collision check inside :py:func:`normalize_feature_bundle` (which
        must defend the un-validated parse boundary) once per segment.
        Same output; one fold per key instead of per segment, which
        matters on the interactive inventory-switch path."""
        segments = self._inventory.segments
        canonical = {
            key: normalize_feature_key(key)
            for key in {k for bundle in segments.values() for k in bundle}
        }
        return {
            seg: {canonical[k]: v for k, v in bundle.items()}
            for seg, bundle in segments.items()
        }

    def get_segment_features(self, segment: str) -> dict[str, str]:
        """Full feature bundle for ``segment``. Missing features
        default to ``'0'``."""
        self._validate_segment(segment)
        return {f: self.segments[segment].get(f, "0") for f in self.features}

    def get_feature_value(self, segment: str, feature: str) -> str:
        """Value of ``feature`` on ``segment`` (``'+'``, ``'-'``, or
        ``'0'``)."""
        self._validate_segment(segment)
        self._validate_feature(feature)
        return self.segments[segment].get(feature, "0")

    def find_segments(
        self,
        feature_spec: Mapping[str, str],
        *,
        mode: MatchMode = MatchMode.STRICT,
    ) -> list[str]:
        """Sorted list of segments matching a (possibly partial) spec.

        ``mode`` selects between :py:class:`MatchMode`'s STRICT
        (default) and WILDCARD interpretations of ``+`` / ``-`` /
        ``"0"`` requests. See :py:class:`MatchMode` for the
        per-cell rules and the design rationale.

        The GUI's feat→seg query path calls this with the default
        strict mode; the wildcard ("Allow underspecified") UI
        toggle threads ``mode=MatchMode.WILDCARD`` from the bridge
        through to here.
        """
        mode = MatchMode(mode)
        for feature, value in feature_spec.items():
            self._validate_feature(feature)
            if value not in VALID_VALUES:
                raise ValueError(
                    f"Invalid feature value '{value}' for '{feature}'"
                )
        return sorted(self._find_segments_unsorted(feature_spec, mode=mode))

    def find_all_minimal_bundles(
        self,
        segments: list[str],
        *,
        mode: MatchMode = MatchMode.STRICT,
        max_bundles: int = 10_000,
        max_nodes: int = _DEFAULT_MAX_BUNDLE_NODES,
    ) -> tuple[Mapping[str, str], ...]:
        """Every minimal feature bundle that characterises ``segments``.

        Under STRICT (default): ``find_segments(B, mode=STRICT) ==
        set(segments)``: round-trip equality. Candidates are
        features where every selected segment shares the same
        explicit ``+`` / ``-`` (a ``"0"`` cell disqualifies the
        feature).

        Under WILDCARD: ``find_segments(B, mode=WILDCARD) ==
        set(segments)``: round-trip under wildcard semantics.
        Candidates widen: a ``(f, "+")`` candidate exists whenever
        no selected segment is explicitly ``-f``; a ``(f, "-")``
        candidate exists whenever no selected segment is explicitly
        ``+f``. A feature with no explicit value in the selection
        contributes BOTH candidates (each excludes a different set
        of outside segments). Bundles emitted here are minimal
        *compatibility* specifications, not minimal strict specs;
        renderers label them as such.

        Returns up to ``max_bundles`` bundles (truncation is
        silent; compare ``len(result)`` to detect).

        Returns ``(EMPTY_BUNDLE,)`` ONLY for the universal class;
        ``()`` for non-NC sets and for ``∅``. The UI presents the
        ``()`` case as "not a natural class" and offers
        :py:meth:`complete_to_minimal_natural_class` for the
        active mode.

        Memoised on ``(frozenset(segments), mode)``: same selection
        with different modes does not collide. Truncated results
        (searches that hit ``max_bundles``) are never cached, so the
        cache stays a pure function of ``(selection, mode)``.
        """
        if not segments or max_bundles <= 0:
            return ()
        mode = MatchMode(mode)
        seg_map = self._inventory.segments
        plus_segs = self.plus_segs
        minus_segs = self.minus_segs
        all_segments = self._all_segments
        for seg in segments:
            if seg not in seg_map:
                raise KeyError(f"Segment '{seg}' not in inventory")
        selected: frozenset[str] = frozenset(segments)
        cache_key = (selected, mode)
        cached = self._bundle_cache_get(cache_key)
        if cached is not None:
            return cached
        outside_set = all_segments - selected
        if not outside_set:
            universal = (_EMPTY_BUNDLE,)
            self._bundle_cache_put(cache_key, universal)
            return universal

        # Candidate generation diverges by mode but the rest of the
        # hitting-set algorithm is identical. ``candidate_pairs`` is
        # the list of (feature, value) constraints the search may
        # choose from; ``excludes_lookup`` maps a candidate to the set
        # of outside segments that constraint rules out.
        if mode is MatchMode.WILDCARD:
            candidate_pairs = self._wildcard_candidate_constraints(selected)
            # A wildcard constraint excludes the EXCLUSIVELY-opposite
            # segments: (f, "+") rules out only ``_minus_excl[f]``,
            # (f, "-") only ``_plus_excl[f]`` the SAME sets the
            # wildcard matcher subtracts, so a bundle the search emits
            # matches exactly what the search believed it matched. A
            # contour segment carries both polarities, sits in neither
            # exclusive set, and is excluded by no constraint (reading
            # the full ``minus_segs`` here once counted it as
            # excludable and the emitted bundle over-matched). ``"0"``
            # outside segments are likewise never excluded; wildcard
            # tolerates them everywhere.
            excludes_lookup: list[frozenset[str]] = [
                (
                    (self._minus_excl[f] & outside_set)
                    if v == "+"
                    else (self._plus_excl[f] & outside_set)
                )
                for f, v in candidate_pairs
            ]
        else:
            candidate_pairs = self._strict_candidate_constraints(selected)
            # Strict excluders: outside segment t is excluded by
            # (f, +) iff t is not explicitly + on f.
            excludes_lookup = [
                (outside_set - (plus_segs[f] if v == "+" else minus_segs[f]))
                for f, v in candidate_pairs
            ]
        if not candidate_pairs:
            # No constraint can be applied; only the universal class
            # contains the selection, and the universal class is
            # ``S`` only when outside is empty (handled above). So
            # this branch means "not a natural class under ``mode``".
            self._bundle_cache_put(cache_key, ())
            return ()

        # Preserve the historical iteration order of ``outside`` so
        # the heavy-hitter sort below is deterministic.
        outside = [s for s in seg_map if s in outside_set]

        # Hitting-set search via bitmask. Each candidate pair gets a
        # bit index 0..N-1; the chosen set, the still-available set,
        # and each excluder become single Python ints. Pairs are
        # ordered by how often they appear in excluders so
        # branch-and-bound prunes earlier.
        n_candidates = len(candidate_pairs)
        counts = [0] * n_candidates
        raw_excluders: list[list[int]] = []
        for seg in outside:
            exc_idxs = [
                i
                for i, excluded in enumerate(excludes_lookup)
                if seg in excluded
            ]
            if not exc_idxs:
                # This outside segment is excluded by NO candidate
                # under the current mode: selection cannot be a
                # natural class.
                self._bundle_cache_put(cache_key, ())
                return ()
            raw_excluders.append(exc_idxs)
            for i in exc_idxs:
                counts[i] += 1
        order = sorted(
            range(n_candidates), key=lambda i: counts[i], reverse=True
        )
        # Map original-index -> new-bit-index so excluder masks can
        # be built in the heavy-hitter ordering.
        old_to_bit = [0] * n_candidates
        for new_idx, old_idx in enumerate(order):
            old_to_bit[old_idx] = 1 << new_idx
        # Many outside segments share an exclusion pattern (identical
        # candidate sets rule them out), and duplicate masks impose
        # the same coverage constraint. Deduplicate once so the
        # search scans each distinct constraint exactly once.
        excluder_bits = sorted(
            {
                sum(old_to_bit[i] for i in exc_idxs)
                for exc_idxs in raw_excluders
            }
        )
        ordered_pairs = [candidate_pairs[i] for i in order]
        n = n_candidates
        # Track mutually-exclusive polarity siblings so selecting
        # (f, '+') immediately bans (f, '-') in the same subtree (and
        # vice versa). Without this, wildcard searches with many
        # all-'0' features explore exponentially many contradictory
        # covers only to discard them at the leaf.
        conflict_mask = [0] * n
        feat_first_bit: dict[str, int] = {}
        for i, (feat, _val) in enumerate(ordered_pairs):
            other = feat_first_bit.get(feat)
            if other is None:
                feat_first_bit[feat] = i
            else:
                conflict_mask[i] |= 1 << other
                conflict_mask[other] |= 1 << i
        all_remaining = [0] * (n + 1)
        for i in range(n - 1, -1, -1):
            all_remaining[i] = all_remaining[i + 1] | (1 << i)

        results: list[dict[str, str]] = []
        nodes_visited = 0
        budget_exceeded = False

        def _bits_to_bundle(bits: int) -> dict[str, str]:
            return {
                ordered_pairs[i][0]: ordered_pairs[i][1]
                for i in range(n)
                if bits & (1 << i)
            }

        # Exact unit propagation on singleton excluders before
        # searching: any constraint covered by only one allowed
        # candidate MUST be picked in every valid bundle, which bans
        # its opposite-polarity sibling. Detects unsatisfiable contour
        # pairs (e.g. outside 'e̞' needing +High and outside 'i' needing
        # -High) immediately instead of exhausting every branch.
        forced_bits = 0
        allowed_start = all_remaining[0]
        pending = excluder_bits
        while True:
            new_forced = 0
            still_pending: list[int] = []
            for eb in pending:
                if eb & forced_bits:
                    continue
                opts = eb & allowed_start
                if not opts:
                    self._bundle_cache_put(cache_key, ())
                    return ()
                if not (opts & (opts - 1)):
                    new_forced |= opts
                else:
                    still_pending.append(eb)
            pending = still_pending
            if not new_forced:
                break
            bits_to_ban = 0
            rem = new_forced
            while rem:
                lsb = rem & -rem
                if lsb & ~allowed_start:
                    self._bundle_cache_put(cache_key, ())
                    return ()
                bits_to_ban |= conflict_mask[lsb.bit_length() - 1]
                rem ^= lsb
            if (forced_bits | new_forced) & bits_to_ban:
                self._bundle_cache_put(cache_key, ())
                return ()
            forced_bits |= new_forced
            allowed_start &= ~bits_to_ban

        # Iterative deepening by exact bundle size guarantees every
        # returned bundle is truly minimum-size even when ``max_bundles``
        # or ``max_nodes`` stops the search early: strictly smaller
        # depths are exhausted before a larger depth is explored.
        def search_at_depth(
            idx: int,
            remaining_picks: int,
            chosen_bits: int,
            uncovered: list[int],
            allowed_bits: int,
        ) -> bool:
            nonlocal nodes_visited, budget_exceeded
            nodes_visited += 1
            if nodes_visited > max_nodes:
                budget_exceeded = True
                return False
            if not uncovered:
                if remaining_picks == 0:
                    results.append(_bits_to_bundle(chosen_bits))
                    return len(results) < max_bundles
                return True
            if remaining_picks == 0 or idx >= n:
                return True
            remaining_bits = all_remaining[idx] & allowed_bits
            if remaining_bits.bit_count() < remaining_picks:
                return True
            for eb in uncovered:
                if not (eb & remaining_bits):
                    return True
            bit = 1 << idx
            if allowed_bits & bit:
                still = [eb for eb in uncovered if not (eb & bit)]
                if not search_at_depth(
                    idx + 1,
                    remaining_picks - 1,
                    chosen_bits | bit,
                    still,
                    allowed_bits & ~conflict_mask[idx],
                ):
                    return False
            remaining_without = all_remaining[idx + 1] & allowed_bits
            if remaining_without.bit_count() < remaining_picks:
                return True
            for eb in uncovered:
                if not (eb & remaining_without):
                    return True
            return search_at_depth(
                idx + 1,
                remaining_picks,
                chosen_bits,
                uncovered,
                allowed_bits,
            )

        if not pending:
            results.append(_bits_to_bundle(forced_bits))
        else:
            available = allowed_start & ~forced_bits
            max_extra = available.bit_count()
            for extra in range(1, max_extra + 1):
                search_at_depth(0, extra, forced_bits, pending, available)
                if results or budget_exceeded:
                    break
        frozen = tuple(MappingProxyType(b) for b in results)
        # Only memoize complete searches. A capped search (``max_bundles``
        # or ``max_nodes``) may be truncated; caching it would poison
        # later calls made with a higher budget.
        if not budget_exceeded and len(results) < max_bundles:
            self._bundle_cache_put(cache_key, frozen)
        return frozen

    def compute_natural_class(
        self,
        segments: list[str],
        *,
        mode: MatchMode = MatchMode.STRICT,
    ) -> Mapping[str, str] | None:
        """One minimal feature bundle characterising the segment set.

        Three distinct return shapes:

        * a non-empty mapping: the minimal feature bundle.
        * an empty mapping: the segments form the universal class
          (every segment in the inventory).
        * ``None``: the segments are not a natural class under
          ``mode``.

        The mapping (when not ``None``) is read-only, a view into
        the per-engine bundle cache.
        """
        mode = MatchMode(mode)
        bundles = self.find_all_minimal_bundles(segments, mode=mode)
        return bundles[0] if bundles else None

    def get_contrastive_features(self) -> list[str]:
        """List of features that are contrastive in the loaded
        inventory. Returns a list for back-compat; prefer the
        :py:attr:`contrastive_features` tuple in new code.
        """
        return list(self.contrastive_features)

    def feature_categories(
        self, segments: list[str]
    ) -> dict[str, FeatureCategory]:
        """Classify every feature against the selected segment set
        into one of seven categories (see
        :py:class:`FeatureCategory`).

        Single source of truth for what "shared", "contrastive",
        and "underspecified" mean. View-models read this once per
        analysis and surface the category in the per-feature row
        state so renderers can show distinct visuals (e.g.
        ``UNDERSPEC_CONFLICT`` rendered differently from
        ``EXPLICIT_CONFLICT``) without inventing their own
        classification logic.

        Empty selection returns an empty dict (no selection => no
        categorisation).

        Hot path: called once per selection change. No memoization
        because the worst case is well under the per-click repaint
        budget; re-run :py:mod:`shared.tests.bench.bench_feature_categories`
        before adding a cache.
        """
        if not segments:
            return {}
        # Validate like every other segment-accepting entry point.
        # A stale selection surviving an inventory switch must raise,
        # not silently skew ``n`` and classify everything as
        # ALL_ZERO / UNDERSPEC_*.
        for seg in segments:
            if seg not in self._all_segments:
                raise KeyError(f"Segment '{seg}' not in inventory")
        selected: frozenset[str] = frozenset(segments)
        plus_segs = self.plus_segs
        minus_segs = self.minus_segs
        spec_segs = self.spec_segs
        n = len(selected)
        out: dict[str, FeatureCategory] = {}
        for feat in self._inventory.features:
            plus_hit = len(selected & plus_segs[feat])
            minus_hit = len(selected & minus_segs[feat])
            spec_hit = len(selected & spec_segs[feat])
            all_specified = spec_hit == n
            if all_specified:
                # The membership caches are TIER-TRUE: a contour segment
                # reaches both polarities and sits in plus_segs AND
                # minus_segs, so both hit counts can equal ``n`` at
                # once. Classify by the value SET, never by which test
                # runs first: ALL_PLUS states the selection's reach is
                # EXACTLY {+}. A selection containing a contour segment
                # on its contouring feature holds both polarities and
                # is an EXPLICIT_CONFLICT, which is what the ± readout
                # renders. (A first-match ``if/elif`` here silently
                # privileged ``+``, the last single-phase read left
                # after the multiset pass.)
                if plus_hit == n and minus_hit == 0:
                    out[feat] = FeatureCategory.ALL_PLUS
                elif minus_hit == n and plus_hit == 0:
                    out[feat] = FeatureCategory.ALL_MINUS
                else:
                    out[feat] = FeatureCategory.EXPLICIT_CONFLICT
                continue
            if plus_hit == 0 and minus_hit == 0:
                out[feat] = FeatureCategory.ALL_ZERO
            elif plus_hit > 0 and minus_hit == 0:
                out[feat] = FeatureCategory.UNDERSPEC_PLUS
            elif minus_hit > 0 and plus_hit == 0:
                out[feat] = FeatureCategory.UNDERSPEC_MINUS
            else:
                out[feat] = FeatureCategory.UNDERSPEC_CONFLICT
        return out

    def common_features(self, segments: list[str]) -> dict[str, str]:
        """Features whose single explicit value is shared by every
        given segment.

        Delegates to :py:meth:`_strict_candidate_constraints` so the
        strict-NC contract has one source of truth across this method,
        :py:meth:`find_all_minimal_bundles`, and
        :py:meth:`complete_to_minimal_natural_class`. A feature the
        whole selection CONTOURS on contributes both polarity pairs to
        the bundle search, but it has no SINGLE shared value to report
        here, so it is omitted (the readout renders it as ``±`` via
        ``EXPLICIT_CONFLICT``, never as one value).
        """
        if not segments:
            return {}
        for seg in segments:
            self._validate_segment(seg)
        shared: dict[str, str] = {}
        dual: set[str] = set()
        for feat, val in self._strict_candidate_constraints(
            frozenset(segments)
        ):
            if feat in dual:
                continue
            if feat in shared:
                del shared[feat]
                dual.add(feat)
            else:
                shared[feat] = val
        return shared

    def _strict_candidate_constraints(
        self, selected: frozenset[str]
    ) -> list[tuple[str, str]]:
        """Strict candidate constraints of ``selected``.

        Returns every ``(feature, value)`` pair where
        ``selected ⊆ plus_segs[f]`` (value ``'+'``) or
        ``selected ⊆ minus_segs[f]`` (value ``'-'``): the only pairs a
        strict natural-class bundle can use without disqualifying some
        member of ``selected``. The membership caches are TIER-TRUE, so
        a feature every member CONTOURS on satisfies BOTH subset tests
        and contributes both pairs (the same pair-list shape as the
        wildcard variant); a feature-to-value dict with a first-match
        ``elif`` used to keep only the plus pair here, silently
        dropping an equally valid minus bundle, so strict detection
        denied classes ``find_segments`` characterizes.

        Does not validate ``selected``; callers that need an
        ``ValueError`` on unknown segments must do that check first
        (this is the engine-internal hot path).
        """
        plus_segs = self.plus_segs
        minus_segs = self.minus_segs
        candidates: list[tuple[str, str]] = []
        for feature in self._inventory.features:
            if selected <= plus_segs[feature]:
                candidates.append((feature, "+"))
            if selected <= minus_segs[feature]:
                candidates.append((feature, "-"))
        return candidates

    def _wildcard_candidate_constraints(
        self, selected: frozenset[str]
    ) -> list[tuple[str, str]]:
        """Wildcard candidate constraints of ``selected``.

        A (feature, value) pair is a wildcard candidate iff no
        selected segment is EXCLUSIVELY the opposite explicit value
        (the exact same ``_minus_excl`` / ``_plus_excl`` sets that
        wildcard matching subtracts):

        - ``(f, '+')`` is a candidate iff
          ``selected & _minus_excl[f] == ∅``: i.e. no member of
          the selection is exclusively ``-f``.
        - ``(f, '-')`` is a candidate iff
          ``selected & _plus_excl[f] == ∅``: i.e. no member is
          exclusively ``+f``.

        A contour segment that reaches both ``+`` and ``-`` on ``f``
        belongs to neither exclusive set, so it matches both
        polarities under wildcard semantics and disqualifies neither.
        A feature with no exclusively-specified value in the selection
        (every member is ``'0'``/absent or contour) yields BOTH
        candidates because neither contradicts. Strict mode silently
        disqualifies that feature; wildcard keeps both options on the
        table for the hitting-set search.

        Returns a list of ``(feature, value)`` pairs preserving
        feature-declaration order. List rather than dict because a
        single feature can produce two candidate entries.
        """
        plus_excl = self._plus_excl
        minus_excl = self._minus_excl
        candidates: list[tuple[str, str]] = []
        for feature in self._inventory.features:
            if not (selected & minus_excl[feature]):
                candidates.append((feature, "+"))
            if not (selected & plus_excl[feature]):
                candidates.append((feature, "-"))
        return candidates

    def project_segments_to_features(
        self, segments: list[str]
    ) -> dict[str, str]:
        """Translate a segment selection into an equivalent
        feature-query spec, suitable for prefilling a feat-to-seg
        panel after switching modes from seg-to-feat.

        Returns the common +/- features of the selection (drops
        ``'0'`` values; the user can re-add underspecification
        deliberately). Empty input produces an empty spec.

        Single source of truth for the seg-to-feat side of the GUI's
        mode-switch projection: the desktop's
        ``ModeController.save_outgoing_state`` and the web bridge
        both call this, so both frontends produce identical
        pre-filled states on toggle.

        The reverse direction (feat-to-seg projection) is just
        :py:meth:`find_segments`.
        """
        return {
            f: v
            for f, v in self.common_features(segments).items()
            if v in ("+", "-")
        }

    def complete_to_minimal_natural_class(
        self,
        segments: list[str],
        *,
        mode: MatchMode = MatchMode.STRICT,
    ) -> NaturalClassCompletion:
        """The smallest natural class containing ``segments`` under
        ``mode``.

        Returns a :py:class:`NaturalClassCompletion`:

        * ``already_natural_class`` → ``selected_minimal_bundles``
          carries the minimal bundles of ``S`` under ``mode``.
        * ``one_minimal_completion`` → ``additions[0]`` carries
          the segments needed to complete ``S`` into a natural
          class under ``mode``. ``selected_minimal_bundles`` is
          empty (callers needing the minimal specs of the
          completed class re-call :py:meth:`find_all_minimal_bundles`
          on ``S ∪ additions[0]``).

        **Algorithm.** Intersect the extents of every candidate
        constraint that doesn't exclude any member of ``S``:

        - STRICT: ``∩{plus_segs[f] | S ⊆ plus_segs[f]} ∩
          {minus_segs[f] | S ⊆ minus_segs[f]}``.
        - WILDCARD: ``∩{all - minus_segs[f] | S ∩ minus_segs[f] = ∅}
          ∩ {all - plus_segs[f] | S ∩ plus_segs[f] = ∅}``.

        ``additions = smallest_class - S``. Guaranteed exact (no
        search budget, no fallback) under either mode. The
        wildcard completion is always a subset of the strict
        completion because wildcard's candidate set is wider.
        """
        mode = MatchMode(mode)
        if not segments:
            return NaturalClassCompletion(
                status="already_natural_class",
                selected_minimal_bundles=(),
                additions=(),
            )
        seg_map = self._inventory.segments
        for seg in segments:
            if seg not in seg_map:
                raise KeyError(f"Segment '{seg}' not in inventory")
        own_bundles = self.find_all_minimal_bundles(segments, mode=mode)
        if own_bundles:
            return NaturalClassCompletion(
                status="already_natural_class",
                selected_minimal_bundles=own_bundles,
                additions=(),
            )
        selected = frozenset(segments)
        plus_segs = self.plus_segs
        minus_segs = self.minus_segs
        smallest_class: frozenset[str] = self._all_segments
        if mode is MatchMode.WILDCARD:
            # Intersect only FORCED (single-polarity) wildcard
            # candidates, using the exclusive sets that wildcard
            # matching subtracts. When every member of S is '0' or
            # contour on a feature, both polarities are mutually
            # exclusive candidates; intersecting BOTH would pretend a
            # single-valued bundle can require +f and -f at once and
            # could yield a bogus empty addition set. Reading
            # ``_plus_excl`` / ``_minus_excl`` (not the full
            # ``plus_segs`` / ``minus_segs``) keeps this in lockstep
            # with ``_wildcard_candidate_constraints`` and
            # ``_find_segments_unsorted`` so contour members never
            # drop a forced polarity or break closure validity.
            plus_excl = self._plus_excl
            minus_excl = self._minus_excl
            for feat in self._inventory.features:
                has_p = bool(selected & plus_excl[feat])
                has_m = bool(selected & minus_excl[feat])
                if has_p and not has_m:
                    smallest_class -= minus_excl[feat]
                elif has_m and not has_p:
                    smallest_class -= plus_excl[feat]
        else:
            # Drop dual-polarity features (where every selected segment
            # contours and satisfies both +f and -f) so the completion
            # is always a valid single-valued strict natural class,
            # mirroring the wildcard forced-only logic above.
            single_polarity: dict[str, str] = {}
            dual: set[str] = set()
            for feat, val in self._strict_candidate_constraints(selected):
                if feat in dual:
                    continue
                if feat in single_polarity:
                    del single_polarity[feat]
                    dual.add(feat)
                else:
                    single_polarity[feat] = val
            for feat, val in single_polarity.items():
                if val == "+":
                    smallest_class &= plus_segs[feat]
                else:
                    smallest_class &= minus_segs[feat]
        # Inventory-declaration order so the UI gets a stable,
        # human-meaningful sequence of additions.
        additions_set = smallest_class - selected
        additions_tuple = tuple(s for s in seg_map if s in additions_set)
        return NaturalClassCompletion(
            status="one_minimal_completion",
            selected_minimal_bundles=(),
            additions=(additions_tuple,),
        )

    def is_natural_class(
        self,
        segments: list[str],
        *,
        mode: MatchMode = MatchMode.STRICT,
    ) -> tuple[bool, tuple[Mapping[str, str], ...]]:
        """Return ``(is_natural_class, minimal_bundles)``.

        STRICT (default): a set is a natural class iff some bundle
        ``B`` satisfies ``find_segments(B, mode=STRICT) == segments``
        under strict equality (``'0' != '+' != '-'``). This is the
        user-typed feat→seg semantics; round-trip exact.

        WILDCARD: same definition with wildcard matching. More
        permissive: many selections that fail under strict
        succeed under wildcard (with shorter, "minimal compatible"
        bundles).

        Returns ``(False, ())`` when no bundle exists under the
        active mode. The UI offers
        :py:meth:`complete_to_minimal_natural_class` for the same
        mode.

        The bundle tuple is a read-only view into the per-engine
        cache; callers may iterate but must not mutate.
        """
        mode = MatchMode(mode)
        bundles = self.find_all_minimal_bundles(segments, mode=mode)
        return bool(bundles), bundles

    def segment_distance(self, seg1: str, seg2: str) -> int:
        """Number of features whose values differ between two
        segments. ``'0'`` counts as different from ``'+'`` or
        ``'-'``."""
        self._validate_segment(seg1)
        self._validate_segment(seg2)
        t1 = self._seg_value_tuples[seg1]
        t2 = self._seg_value_tuples[seg2]
        # ``strict=True``: t1 and t2 come from the same engine, so
        # they must have the same length. A mismatch is a contract
        # bug worth surfacing.
        return sum(1 for a, b in zip(t1, t2, strict=True) if a != b)

    def find_nearest_segments(
        self, segment: str, n: int = 5
    ) -> list[tuple[str, int]]:
        """``n`` closest segments to ``segment`` by feature distance.

        Equivalent to mapping :py:meth:`segment_distance` across the
        inventory but skips the per-pair validation and dictionary
        re-lookup. For inventories on the order of the Hayes count,
        the inner Python overhead dominated.
        """
        self._validate_segment(segment)
        if n <= 0:
            return []
        target = self._seg_value_tuples[segment]
        tuples = self._seg_value_tuples
        distances: list[tuple[str, int]] = []
        for other, values in tuples.items():
            if other == segment:
                continue
            distances.append(
                (
                    other,
                    sum(
                        1
                        for a, b in zip(target, values, strict=True)
                        if a != b
                    ),
                )
            )
        distances.sort(key=lambda x: (x[1], x[0]))
        return distances[:n]

    def get_inventory_stats(self) -> dict[str, int | float | str]:
        """Summary stats: name, segment/feature counts, contrastive
        count, average distance.

        ``avg_feature_distance`` is ``O(n^2 * |features|)`` over the
        inventory and is recomputed on every call. Callers that hit
        this on a hot path should cache the result themselves.
        """
        # ``or "Unknown"`` (not a ``.get`` default) so a present-but-
        # empty or ``None`` name still reads "Unknown" rather than
        # stringifying to "" or "None" in the stats line.
        name = self.metadata.get("name") or "Unknown"
        stats: dict[str, int | float | str] = {
            "name": str(name),
            "segment_count": len(self.segments),
            "feature_count": len(self.features),
            "contrastive_features": len(self.contrastive_features),
        }
        if len(self.segments) > 1:
            tuples = list(self._seg_value_tuples.values())
            n = len(tuples)
            total = 0
            for i in range(n):
                ti = tuples[i]
                for j in range(i + 1, n):
                    tj = tuples[j]
                    total += sum(
                        1 for a, b in zip(ti, tj, strict=True) if a != b
                    )
            count = n * (n - 1) // 2
            stats["avg_feature_distance"] = total / count
        else:
            stats["avg_feature_distance"] = 0.0
        return stats
