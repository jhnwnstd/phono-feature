# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Multi-phase JSON-to-:py:class:`Inventory` validation pipeline.

Extracted from :py:mod:`phonology_shared.data.inventory` so that
module can host the public ``Inventory`` dataclass + its short
methods without burying the surface under ~600 lines of validators.
Every function here is pure (apart from the shared
:py:class:`_ValidationContext` it threads through) and called only
by :py:meth:`Inventory.parse`.

Circular-import note: :py:meth:`Inventory.parse` lazy-imports this
module inside the method body, so the top-level
``from phonology_shared.data.inventory import ...`` below resolves
cleanly: by the time this module is first imported, ``inventory``
has finished its top-level execution.

Pipeline (every phase is pure; the
:py:class:`_ValidationContext` is the only mutable state):

  1. :py:func:`_decode_top_level` -> :py:class:`_RawInventory`.
     Top-level shape, schema_version, presence of the two required
     keys. Fatal failures raise immediately because every later
     check would be meaningless.
  2. :py:func:`_validate_features` -> :py:class:`_FeatureTable`.
     Declared feature names + alias-aware lookup map.
  3. :py:func:`_validate_segments` -> mapping of canonical labels
     to validated bundles. Bundle feature keys are folded onto the
     declared canonical names via the :py:class:`_FeatureTable`.
  4. :py:func:`_assemble_inventory` -> the final
     :py:class:`Inventory` (metadata, name, advisories).

:py:func:`run_parse` orchestrates the four phases and is the single
entry point :py:meth:`Inventory.parse` calls.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Any

from phonology_shared.data.inventory import (
    CURRENT_SCHEMA_VERSION,
    SUPPORTED_SCHEMA_VERSIONS,
    VALID_VALUES,
    FeatureValue,
    ValidationError,
    ValidationIssue,
    _canonicalize_name,
    _disallowed_format_chars,
    _ipa_confusable_notes,
    _ipa_normalize_segment,
    _IssueCodes,
    _ValidationContext,
    canonicalize_segment_label,
    normalize_feature_key,
)
from phonology_shared.data.limits import (
    ADVISORY_FEATURE_THRESHOLD,
    ADVISORY_SEGMENT_THRESHOLD,
    MAX_FEATURES,
    MAX_NAME_LENGTH,
    MAX_SEGMENTS,
    MAX_SEQUENCE_LEN,
)

if TYPE_CHECKING:
    from phonology_shared.data.inventory import Inventory

#: Value-string -> :py:class:`FeatureValue` member. Bundle validation
#: coerces one cell per (segment, feature), tens of thousands on a dense
#: corpus load, and ``FeatureValue(raw)`` pays the full ``EnumType``
#: lookup each time. A plain dict ``get`` on the three valid strings is
#: the same coercion without the enum machinery; a miss (``None``) is the
#: invalid-value case the caller already reports. Derived from the enum
#: so a new member needs no edit here (mirrors ``VALID_VALUES``).
_VALUE_BY_STR: dict[str, FeatureValue] = {v.value: v for v in FeatureValue}


@dataclass(frozen=True, slots=True)
class _RawInventory:
    """Top-level shape after the decode-and-classify phase.

    Fields are still loosely typed (``Any`` for individual feature
    entries and segment bundles) because the per-field validators
    consume them next. The phase boundary exists to (a) guarantee
    every downstream phase sees a real dict at the top level and a
    real list/dict for the two big slots, and (b) cache the
    schema-version + extras split so it isn't recomputed.
    """

    schema_version: int
    metadata: Mapping[str, Any]
    features: list[Any] | None
    segments: Mapping[Any, Any] | None
    explicit_metadata: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class _FeatureTable:
    """Result of the feature-list validation phase.

    Bundle validation reads this instead of a raw ``set[str]`` so it
    can fold bundle keys onto the declared canonical names via
    :py:attr:`normalized_to_canonical` (the alias-aware match). When
    a bundle uses ``"r-colored"`` against a declared ``"Rhotic"``,
    both normalize to ``"rhotic"``; the bundle key folds onto
    ``"Rhotic"`` in the stored bundle.
    """

    names: tuple[str, ...]
    declared: frozenset[str]
    normalized_to_canonical: Mapping[str, str]
    # True when the features slot failed wholesale (missing key, not
    # a list, over the cap). Bundle-key resolution skips per-key
    # "not declared" errors against an invalid table; thousands of
    # them would bury the one actionable features-level message.
    invalid: bool = False


def _validate_features(
    features_raw: Any, ctx: _ValidationContext
) -> _FeatureTable:
    """Return a :py:class:`_FeatureTable` describing the declared
    features. Issues are recorded on ``ctx``; the caller decides
    whether to raise once every phase has run.

    Names are stored in canonical form (NFC + stripped) so downstream
    lookups never see two spellings of the same intended identity.
    """
    empty = _FeatureTable(
        names=(),
        declared=frozenset(),
        normalized_to_canonical={},
        invalid=True,
    )
    if not isinstance(features_raw, list):
        ctx.error(
            _IssueCodes.FEATURES_NOT_LIST,
            ("features",),
            f"'features' must be a list of strings, "
            f"got {type(features_raw).__name__}",
        )
        return empty

    if len(features_raw) > MAX_FEATURES:
        ctx.error(
            _IssueCodes.FEATURES_OVER_CAP,
            ("features",),
            f"'features' has {len(features_raw)} entries; "
            f"hard cap is {MAX_FEATURES}",
        )
        # Refuse to truncate. If the file is this far out of bounds,
        # it is almost certainly authored wrong, and per-feature noise
        # would drown the actionable message.
        return empty

    valid: list[str] = []
    seen: set[str] = set()
    # Original spelling per canonical name so a collision message can
    # show the user both forms.
    canonical_origin: dict[str, str] = {}
    for i, f in enumerate(features_raw):
        path: tuple[str | int, ...] = ("features", i)
        if not isinstance(f, str):
            ctx.error(
                _IssueCodes.FEATURE_NOT_STRING,
                path,
                f"'features[{i}]' is not a string "
                f"(got {type(f).__name__}: {f!r})",
            )
            continue
        if len(f) > MAX_NAME_LENGTH:
            ctx.error(
                _IssueCodes.FEATURE_OVER_LENGTH,
                path,
                f"'features[{i}]' is {len(f)} chars; "
                f"max is {MAX_NAME_LENGTH}",
            )
            continue
        canonical = _canonicalize_name(f)
        if not canonical:
            ctx.error(
                _IssueCodes.FEATURE_EMPTY,
                path,
                f"'features[{i}]' is empty after canonicalization",
            )
            continue
        invisible = _disallowed_format_chars(canonical)
        if invisible:
            ctx.error(
                _IssueCodes.FEATURE_INVISIBLE_CHAR,
                path,
                f"'features[{i}]' ({f!r}) contains invisible "
                f"format character(s): {invisible}; these have no use "
                f"in feature identifiers and would create distinct keys "
                f"that look identical",
            )
            continue
        if canonical in seen:
            prior = canonical_origin[canonical]
            if prior == f:
                ctx.error(
                    _IssueCodes.FEATURE_DUPLICATE,
                    path,
                    f"'features' contains duplicate {f!r}",
                )
            else:
                # Two distinct spellings collapsed to the same identity
                # (for example " Voice " vs "Voice", or NFC vs NFD of
                # "é").
                ctx.error(
                    _IssueCodes.FEATURE_CANONICAL_COLLISION,
                    path,
                    f"features {prior!r} and {f!r} are the same "
                    f"after canonicalization ({canonical!r}); "
                    f"rename or remove one",
                )
            continue
        seen.add(canonical)
        canonical_origin[canonical] = f
        valid.append(canonical)

    # Alias-collision check on :py:func:`normalize_feature_key`
    # (case and delimiter folding). "DelRel" and "delayed_release"
    # are distinct in canonical form (different case + underscores)
    # but engine consumers fold them. Catching at the parser
    # boundary means the engine never has to defend against
    # ``AliasCollisionError`` downstream.
    by_alias: dict[str, list[str]] = {}
    normalized_to_canonical: dict[str, str] = {}
    for f in valid:
        norm = normalize_feature_key(f)
        by_alias.setdefault(norm, []).append(f)
    for normalized, originals in by_alias.items():
        if len(originals) > 1:
            ctx.error(
                _IssueCodes.FEATURE_ALIAS_COLLISION,
                ("features",),
                f"features {sorted(originals)} collide after "
                f"normalization to {normalized!r}; rename or remove one",
            )
        else:
            # Only build the alias map when there is no collision;
            # the bundle-key alias-aware lookup would be ambiguous
            # otherwise, and the collision issue above already
            # tells the user to fix it.
            normalized_to_canonical[normalized] = originals[0]
    return _FeatureTable(
        names=tuple(valid),
        declared=frozenset(seen),
        normalized_to_canonical=MappingProxyType(normalized_to_canonical),
    )


def _canonicalize_segment_key(
    seg_name: Any,
    ctx: _ValidationContext,
) -> str | None:
    """Run the canonicalisation, invisible-character, and length
    checks for one segment key. Returns the canonical key on
    success or ``None`` on failure (recording the issue on ``ctx``).
    Split out of :py:func:`_validate_segments` so the checks are
    independently testable and the driver loop stays scannable.
    """
    path: tuple[str | int, ...] = ("segments", seg_name)
    if not isinstance(seg_name, str) or not seg_name:
        ctx.error(
            _IssueCodes.SEGMENT_KEY_TYPE,
            path,
            f"segment key {seg_name!r} must be a non-empty string",
        )
        return None
    if len(seg_name) > MAX_NAME_LENGTH:
        ctx.error(
            _IssueCodes.SEGMENT_KEY_OVER_LENGTH,
            path,
            f"segment key {seg_name!r} is {len(seg_name)} "
            f"chars; max is {MAX_NAME_LENGTH}",
        )
        return None
    canonical_seg = _canonicalize_name(seg_name)
    if not canonical_seg:
        ctx.error(
            _IssueCodes.SEGMENT_KEY_EMPTY,
            path,
            f"segment key {seg_name!r} is empty after canonicalization",
        )
        return None
    # Domain-specific identity folding (ASCII g->ɡ, '->ʼ) runs
    # AFTER NFC canonicalization but BEFORE the collision check so
    # an inventory containing both "g" and "ɡ" is detected as a
    # duplicate rather than silently kept as two distinct keys.
    canonical_seg = _ipa_normalize_segment(canonical_seg)
    invisible = _disallowed_format_chars(canonical_seg)
    if invisible:
        ctx.error(
            _IssueCodes.SEGMENT_KEY_INVISIBLE_CHAR,
            path,
            f"segment key {seg_name!r} contains invisible "
            f"format character(s): {invisible}; these would create "
            f"a distinct segment that looks identical to another",
        )
        return None
    return canonical_seg


def _resolve_bundle_feature_key(
    raw_feature_name: str,
    canonical_feature: str,
    canonical_seg: str,
    feature_table: _FeatureTable,
    ctx: _ValidationContext,
) -> str | None:
    """Resolve a bundle's raw feature key to a declared canonical
    feature name. Returns ``None`` (with an issue recorded) when the
    key does not match any declared feature, even after alias
    folding.

    ``canonical_feature`` is the caller's already-computed
    :py:func:`_canonicalize_name` of ``raw_feature_name`` (the caller
    needs it for its own non-empty guard), passed in so the NFC+strip
    is not repeated for every one of the tens of thousands of cells on
    a dense corpus load.

    Resolution order: (1) direct canonical match against the
    declared name (NFC+strip); (2) alias-aware match via
    :py:func:`normalize_feature_key` against
    :py:attr:`_FeatureTable.normalized_to_canonical`. Case (2) is the
    bundle-side counterpart to the declared-feature alias rule: if
    both ``r-colored`` and ``Rhotic`` normalize to ``rhotic`` and
    only ``Rhotic`` is declared, the bundle key folds onto ``Rhotic``
    so engine code and on-disk storage stay consistent.
    """
    if canonical_feature in feature_table.declared:
        return canonical_feature
    normalized = normalize_feature_key(raw_feature_name)
    aliased = feature_table.normalized_to_canonical.get(normalized)
    if aliased is not None:
        return aliased
    if feature_table.invalid:
        # The features slot already failed wholesale and recorded
        # the actionable error. Reporting every bundle key as "not
        # declared" against the placeholder table would emit one
        # issue per cell (thousands on a dense inventory) for a
        # single root cause.
        return None
    ctx.error(
        _IssueCodes.BUNDLE_FEATURE_NOT_DECLARED,
        ("segments", canonical_seg, raw_feature_name),
        f"segment {canonical_seg!r}: feature "
        f"{raw_feature_name!r} is not declared in 'features'",
    )
    return None


def _validate_segment_bundle(
    canonical_seg: str,
    seg_feats: Any,
    feature_table: _FeatureTable,
    ctx: _ValidationContext,
) -> Mapping[str, FeatureValue] | None:
    """Validate one segment's feature bundle.

    Returns a read-only mapping on success, or ``None`` when the bundle
    is not an object and the whole segment should be skipped.

    Invalid feature entries are reported and dropped. The caller later
    raises if any issues were collected, so the partial bundle exists
    only to keep collecting all validation errors in one pass.

    Bundle feature keys are resolved via
    :py:func:`_resolve_bundle_feature_key`, which accepts aliases
    that normalize to the same key as a declared feature (e.g.
    ``"r-colored"`` against a declared ``"Rhotic"``). The stored
    bundle key is always the declared canonical name.
    """
    bundle_path: tuple[str | int, ...] = ("segments", canonical_seg)
    if not isinstance(seg_feats, dict):
        ctx.error(
            _IssueCodes.BUNDLE_NOT_OBJECT,
            bundle_path,
            f"segment {canonical_seg!r}: bundle must be an "
            f"object, got {type(seg_feats).__name__}",
        )
        return None

    validated: dict[str, FeatureValue] = {}
    original_by_canonical: dict[str, str] = {}
    declared = feature_table.declared

    for raw_feature_name, raw_feature_value in seg_feats.items():
        # FAST PATH: the raw key IS a declared canonical name, which is
        # every machine-written bundle (PHOIBLE materialization, editor
        # saves, the bundled inventories). A declared name already
        # passed the type / length / canonicalization guards when the
        # feature table was built, and canonicalization is idempotent,
        # so resolution is the identity and the guards below could only
        # pass; skip straight to the collision and value checks. The
        # error paths build their JSON path tuple inline, so the happy
        # path allocates nothing per cell beyond the dict write.
        if raw_feature_name in declared:
            canonical_feature = raw_feature_name
        else:
            if not isinstance(raw_feature_name, str) or not raw_feature_name:
                ctx.error(
                    _IssueCodes.BUNDLE_FEATURE_KEY_TYPE,
                    ("segments", canonical_seg, raw_feature_name),
                    f"segment {canonical_seg!r}: feature key "
                    f"{raw_feature_name!r} must be a non-empty string",
                )
                continue

            if len(raw_feature_name) > MAX_NAME_LENGTH:
                ctx.error(
                    _IssueCodes.BUNDLE_FEATURE_KEY_OVER_LENGTH,
                    ("segments", canonical_seg, raw_feature_name),
                    f"segment {canonical_seg!r}: feature key "
                    f"{raw_feature_name!r} is {len(raw_feature_name)} "
                    f"chars; max is {MAX_NAME_LENGTH}",
                )
                continue

            canonical_feature_name = _canonicalize_name(raw_feature_name)
            if not canonical_feature_name:
                ctx.error(
                    _IssueCodes.BUNDLE_FEATURE_KEY_EMPTY,
                    ("segments", canonical_seg, raw_feature_name),
                    f"segment {canonical_seg!r}: feature key "
                    f"{raw_feature_name!r} is empty after canonicalization",
                )
                continue

            resolved = _resolve_bundle_feature_key(
                raw_feature_name,
                canonical_feature_name,
                canonical_seg,
                feature_table,
                ctx,
            )
            if resolved is None:
                continue
            canonical_feature = resolved

        prior_feature_name = original_by_canonical.get(canonical_feature)
        if prior_feature_name is not None:
            ctx.error(
                _IssueCodes.BUNDLE_FEATURE_KEY_COLLISION,
                ("segments", canonical_seg, raw_feature_name),
                f"segment {canonical_seg!r}: feature keys "
                f"{prior_feature_name!r} and {raw_feature_name!r} resolve "
                f"to the same declared feature ({canonical_feature!r}); "
                f"rename or remove one",
            )
            continue

        original_by_canonical[canonical_feature] = raw_feature_name

        if not isinstance(raw_feature_value, str):
            # Checked BEFORE the dict lookup: an unhashable value (a
            # list cell in hand-edited JSON) must report as a type
            # error, not crash the ``.get``.
            ctx.error(
                _IssueCodes.BUNDLE_VALUE_TYPE,
                ("segments", canonical_seg, raw_feature_name),
                f"segment {canonical_seg!r}."
                f"{canonical_feature!r}: value must be a string, got "
                f"{type(raw_feature_value).__name__} "
                f"({raw_feature_value!r})",
            )
            continue

        typed_value = _VALUE_BY_STR.get(raw_feature_value)
        if typed_value is None:
            ctx.error(
                _IssueCodes.BUNDLE_VALUE_INVALID,
                ("segments", canonical_seg, raw_feature_name),
                f"segment {canonical_seg!r}."
                f"{canonical_feature!r}: invalid value "
                f"{raw_feature_value!r} (expected one of "
                f"{sorted(str(v) for v in VALID_VALUES)})",
            )
            continue

        validated[canonical_feature] = typed_value

    return MappingProxyType(validated)


def _validate_segments(
    segments_raw: Any,
    feature_table: _FeatureTable,
    ctx: _ValidationContext,
) -> Mapping[str, Mapping[str, FeatureValue]]:
    """Return a read-only mapping of validated segment labels to bundles.

    Labels are arbitrary identifiers, canonicalized only for stable
    identity and collision detection. Each bundle is validated against
    the declared feature table via alias-aware key resolution.
    """
    if not isinstance(segments_raw, dict):
        ctx.error(
            _IssueCodes.SEGMENTS_NOT_OBJECT,
            ("segments",),
            f"'segments' must be an object, "
            f"got {type(segments_raw).__name__}",
        )
        return MappingProxyType({})

    if len(segments_raw) > MAX_SEGMENTS:
        ctx.error(
            _IssueCodes.SEGMENTS_OVER_CAP,
            ("segments",),
            f"'segments' has {len(segments_raw)} entries; "
            f"hard cap is {MAX_SEGMENTS}",
        )
        return MappingProxyType({})

    validated_segments: dict[str, Mapping[str, FeatureValue]] = {}
    original_by_canonical: dict[str, str] = {}

    for raw_segment_label, raw_feature_bundle in segments_raw.items():
        canonical_segment = _canonicalize_segment_key(raw_segment_label, ctx)
        if canonical_segment is None:
            continue

        prior_label = original_by_canonical.get(canonical_segment)
        if prior_label is not None:
            ctx.error(
                _IssueCodes.SEGMENT_KEY_COLLISION,
                ("segments", raw_segment_label),
                f"segments {prior_label!r} and "
                f"{raw_segment_label!r} are the same after "
                f"canonicalization ({canonical_segment!r}); "
                f"rename or remove one",
            )
            continue

        validated_bundle = _validate_segment_bundle(
            canonical_segment, raw_feature_bundle, feature_table, ctx
        )
        if validated_bundle is None:
            continue

        validated_segments[canonical_segment] = validated_bundle
        original_by_canonical[canonical_segment] = raw_segment_label

    return MappingProxyType(validated_segments)


def _decode_top_level(
    raw: Any, ctx: _ValidationContext
) -> _RawInventory | None:
    """Top-level shape + schema-version phase.

    Returns ``None`` on a fatal shape failure (so the caller can
    raise immediately; downstream phases would have nothing to
    validate). Successful return guarantees a real dict at the top
    and a validated :py:attr:`_RawInventory.schema_version`.
    Missing or wrong ``features`` / ``segments`` keys are recorded
    as issues but the per-key validators still run on whatever was
    provided, so the user sees every problem in one pass.
    """
    if not isinstance(raw, dict):
        ctx.error(
            _IssueCodes.TOP_LEVEL_NOT_OBJECT,
            (),
            f"top-level JSON value must be an object, "
            f"got {type(raw).__name__}",
        )
        return None

    # Schema version is checked before per-field validation: if we
    # cannot read the format, every subsequent issue is meaningless.
    # Missing is treated as version 1 so files written before this
    # field existed load without migration.
    schema_version = CURRENT_SCHEMA_VERSION
    if "schema_version" in raw:
        sv = raw["schema_version"]
        # bool is a subclass of int; reject it explicitly so True
        # and False cannot sneak through as "schema_version 1".
        if isinstance(sv, bool) or not isinstance(sv, int):
            ctx.error(
                _IssueCodes.SCHEMA_VERSION_TYPE,
                ("schema_version",),
                f"'schema_version' must be an integer, "
                f"got {type(sv).__name__}",
            )
            return None
        if sv not in SUPPORTED_SCHEMA_VERSIONS:
            supported = ", ".join(
                str(v) for v in sorted(SUPPORTED_SCHEMA_VERSIONS)
            )
            ctx.error(
                _IssueCodes.SCHEMA_VERSION_UNSUPPORTED,
                ("schema_version",),
                f"unsupported schema_version {sv}; "
                f"this build reads version(s) {supported}",
            )
            return None
        schema_version = sv

    features_raw: list[Any] | None
    if "features" not in raw:
        ctx.error(
            _IssueCodes.MISSING_FEATURES,
            ("features",),
            "missing required key 'features'",
        )
        features_raw = None
    else:
        features_raw = raw["features"]

    segments_raw: Mapping[Any, Any] | None
    if "segments" not in raw:
        ctx.error(
            _IssueCodes.MISSING_SEGMENTS,
            ("segments",),
            "missing required key 'segments'",
        )
        segments_raw = None
    else:
        segments_raw = raw["segments"]

    explicit_metadata = raw.get("metadata")
    if "metadata" in raw and not isinstance(explicit_metadata, dict):
        # Anything other than an object would be silently dropped by
        # assembly and then lost on the next save. The module rejects
        # silent data loss everywhere else (duplicate keys, alias
        # collisions); a stray string or list here gets the same
        # treatment.
        ctx.error(
            _IssueCodes.METADATA_NOT_OBJECT,
            ("metadata",),
            f"'metadata' must be an object, "
            f"got {type(explicit_metadata).__name__}",
        )
    explicit_metadata_view: Mapping[str, Any] | None = (
        MappingProxyType(dict(explicit_metadata))
        if isinstance(explicit_metadata, dict)
        else None
    )

    # The display name may live in the explicit metadata object or as
    # a top-level extra; assembly falls back to "Untitled Inventory"
    # for a MISSING name, which is fine, but a present non-string
    # name would be silently replaced (and the original lost on
    # round-trip), so it is rejected here while issues can still be
    # collected.
    raw_name: Any = None
    if explicit_metadata_view is not None and "name" in explicit_metadata_view:
        raw_name = explicit_metadata_view["name"]
    elif "name" in raw:
        raw_name = raw["name"]
    if raw_name is not None and not isinstance(raw_name, str):
        ctx.error(
            _IssueCodes.METADATA_NAME_NOT_STRING,
            ("metadata", "name"),
            f"inventory name must be a string, "
            f"got {type(raw_name).__name__} ({raw_name!r})",
        )

    return _RawInventory(
        schema_version=schema_version,
        metadata=MappingProxyType(dict(raw)),
        features=features_raw,
        segments=segments_raw,
        explicit_metadata=explicit_metadata_view,
    )


def _fold_onto_declared(
    raw: Mapping[str, Any],
    declared_by_canonical: Mapping[str, str],
    transform: Callable[[Any], Any],
    *,
    channel: str = "",
    collision_code: str = _IssueCodes.BUNDLE_FEATURE_KEY_COLLISION,
    source: str | None = None,
) -> dict[str, dict[str, Any]]:
    """Fold each per-segment bundle's segment label onto the canonical
    segment key and its feature keys onto the declared canonical names,
    dropping keys that match none and empty bundles. ``transform`` maps
    each raw value to its stored form. ONE rule for both the
    secondary-bundle and value-sequence folds so the two
    contour-metadata channels cannot drift apart.

    Canonical segment-key collisions are rejected earlier in
    :py:func:`_walk_channel`; canonical/alias feature-key collisions
    within a bundle raise :py:class:`ValidationError` instead of
    silently overwriting an earlier key."""
    folded: dict[str, dict[str, Any]] = {}
    prefix = f"{source}: " if source else ""
    for seg, bundle in raw.items():
        if not isinstance(bundle, Mapping):
            continue
        canonical_seg = (
            canonicalize_segment_label(seg) if isinstance(seg, str) else seg
        )
        declared_bundle: dict[str, Any] = {}
        origin_by_declared: dict[str, str] = {}
        for raw_key, value in bundle.items():
            if not isinstance(raw_key, str):
                continue
            declared = declared_by_canonical.get(
                normalize_feature_key(raw_key)
            )
            if declared is None:
                continue
            prior = origin_by_declared.get(declared)
            if prior is not None:
                label = f"{channel}[{seg!r}]" if channel else repr(seg)
                path: tuple[str | int, ...] = (
                    ("metadata", channel, str(seg), raw_key)
                    if channel
                    else (str(seg), raw_key)
                )
                msg = (
                    f"{prefix}{label}: feature keys {prior!r} and "
                    f"{raw_key!r} resolve to the same declared feature "
                    f"({declared!r}); rename or remove one"
                )
                raise ValidationError(
                    (
                        ValidationIssue(
                            code=collision_code, path=path, message=msg
                        ),
                    )
                )
            origin_by_declared[declared] = raw_key
            declared_bundle[declared] = transform(value)
        if declared_bundle:
            folded[canonical_seg] = declared_bundle
    return folded


def _collect_metadata(raw_inv: _RawInventory) -> dict[str, Any]:
    """Metadata from both conventions: top-level extras (older shape)
    and an explicit ``metadata`` object (Hayes shape). The explicit
    object wins on key collision so callers can override.

    Shared by :py:func:`_validate_contour_metadata` and
    :py:func:`_assemble_inventory` so the validator and the assembler
    cannot disagree about WHICH ``segment_sequences`` is the real one:
    validating the top-level copy while assembling the explicit one
    would let an invalid sequence through.
    """
    metadata: dict[str, Any] = {}
    for key, value in raw_inv.metadata.items():
        # ``schema_version`` lives at the top level for tooling
        # visibility; never duplicate it into metadata or it would
        # round-trip into two places on save.
        if key in ("features", "segments", "metadata", "schema_version"):
            continue
        metadata[key] = value
    if raw_inv.explicit_metadata is not None:
        metadata.update(raw_inv.explicit_metadata)
    return metadata


def _validate_contour_metadata(
    raw_inv: _RawInventory, ctx: _ValidationContext
) -> None:
    """Validate the two contour-metadata channels against the tier
    alphabet, so :py:meth:`Inventory.sequences` can only ever hand out
    NON-EMPTY sequences over ``+`` / ``-`` / ``0``.

    Both channels reach a tier. ``segment_sequences`` is stored as one
    directly; ``segment_secondary`` is reconstructed into a two-value
    tier by the legacy back-compat branch of
    :py:meth:`Inventory.sequences`. So both are validated here, or the
    invariant would hold on one path and not the other.

    This belongs at the parse boundary, NOT in
    :py:func:`~phonology_shared.data.tiers.align` or the grouper's
    phase reconstruction. Those index position ``0`` of every tier
    unguarded, which is correct GIVEN the invariant; making them
    defensive instead would spread a structural-validation job across
    every consumer and still leave the bad data in the Inventory.

    Keys are NOT checked here: an undeclared feature key is dropped at
    fold time (see :py:func:`_fold_onto_declared`), which is a
    deliberate refusal to invent a feature, not an error.
    """
    metadata = _collect_metadata(raw_inv)
    # ``vowel_secondary`` is the pre-rename spelling the assembler
    # migrates; validate whichever the file actually carries.
    secondary = metadata.get("segment_secondary")
    if secondary is None:
        secondary = metadata.get("vowel_secondary")
    _validate_sequence_channel(metadata.get("segment_sequences"), ctx)
    _validate_secondary_channel(secondary, ctx)


def _walk_channel(
    channel: Any,
    name: str,
    not_object_code: str,
    bundle_not_object_code: str,
    key_collision_code: str,
    ctx: _ValidationContext,
) -> Iterator[tuple[Any, tuple[str | int, ...], Mapping[str, Any]]]:
    """Yield ``(segment, path, bundle)`` for each well-shaped per-segment
    bundle in a contour-metadata channel, reporting SHAPE failures and
    canonical segment-key collisions itself.

    Both channels are ``{segment: {feature: ...}}`` and differ only in
    what sits at the leaf, so the walk is shared for the same reason
    :py:func:`_fold_onto_declared` is: a shape check added to one
    channel and not the other is exactly how the two would drift. The
    leaf check stays with each caller, where the shapes genuinely
    differ.
    """
    if channel is None:
        return
    root: tuple[str | int, ...] = ("metadata", name)
    if not isinstance(channel, Mapping):
        ctx.error(
            not_object_code,
            root,
            f"metadata.{name} must be an object mapping segment to a "
            f"per-feature bundle",
        )
        return
    seen_canonical: dict[str, str] = {}
    for seg, bundle in channel.items():
        seg_path: tuple[str | int, ...] = (*root, str(seg))
        if isinstance(seg, str):
            canonical_seg = canonicalize_segment_label(seg)
            prior = seen_canonical.get(canonical_seg)
            if prior is not None:
                ctx.error(
                    key_collision_code,
                    seg_path,
                    f"{name} keys {prior!r} and {seg!r} are the same "
                    f"after canonicalization ({canonical_seg!r}); "
                    f"rename or remove one",
                )
                continue
            seen_canonical[canonical_seg] = seg
        if not isinstance(bundle, Mapping):
            ctx.error(
                bundle_not_object_code,
                seg_path,
                f"{name}[{seg!r}] must be an object mapping feature to "
                f"a value",
            )
            continue
        yield seg, seg_path, bundle


def _validate_sequence_channel(
    sequences: Any, ctx: _ValidationContext
) -> None:
    """``segment_sequences``: ``{segment: {feature: [value, ...]}}``.
    The leaf is a SEQUENCE, so it is checked for list-ness, non-
    emptiness, and alphabet."""
    for seg, seg_path, bundle in _walk_channel(
        sequences,
        "segment_sequences",
        _IssueCodes.SEQUENCES_NOT_OBJECT,
        _IssueCodes.SEQUENCES_BUNDLE_NOT_OBJECT,
        _IssueCodes.SEQUENCES_KEY_COLLISION,
        ctx,
    ):
        for feat, seq in bundle.items():
            path: tuple[str | int, ...] = (*seg_path, str(feat))
            # A bare string is iterable but is not a value SEQUENCE;
            # accepting it would silently read "+-" as two phases.
            if isinstance(seq, (str, bytes)) or not isinstance(
                seq, (list, tuple)
            ):
                ctx.error(
                    _IssueCodes.SEQUENCE_NOT_LIST,
                    path,
                    f"segment_sequences[{seg!r}][{feat!r}] must be a "
                    f"list of values, got {type(seq).__name__}",
                )
                continue
            if not seq:
                ctx.error(
                    _IssueCodes.SEQUENCE_EMPTY,
                    path,
                    f"segment_sequences[{seg!r}][{feat!r}] is empty; a "
                    f"value sequence must state at least one value "
                    f"(omit the feature to say nothing about it)",
                )
                continue
            if len(seq) > MAX_SEQUENCE_LEN:
                ctx.error(
                    _IssueCodes.SEQUENCE_OVER_CAP,
                    path,
                    f"segment_sequences[{seg!r}][{feat!r}] has {len(seq)} "
                    f"entries; hard cap is {MAX_SEQUENCE_LEN}",
                )
                continue
            # Check ``isinstance(v, str)`` before membership testing so
            # unhashable elements (nested lists/dicts) become a clean
            # ValidationError instead of a TypeError.
            bad = [
                v
                for v in seq
                if not isinstance(v, str) or v not in VALID_VALUES
            ]
            if bad:
                ctx.error(
                    _IssueCodes.SEQUENCE_VALUE_INVALID,
                    path,
                    f"segment_sequences[{seg!r}][{feat!r}] has "
                    f"value(s) {bad!r} outside the +/-/0 alphabet",
                )


def _validate_secondary_channel(
    secondary: Any, ctx: _ValidationContext
) -> None:
    """``segment_secondary``: ``{segment: {feature: value}}``. The leaf
    is a SINGLE value, so only the alphabet applies. Reaches a tier
    through the back-compat branch of :py:meth:`Inventory.sequences`,
    which is why it is policed at all."""
    for seg, seg_path, bundle in _walk_channel(
        secondary,
        "segment_secondary",
        _IssueCodes.SECONDARY_NOT_OBJECT,
        _IssueCodes.SECONDARY_BUNDLE_NOT_OBJECT,
        _IssueCodes.SECONDARY_KEY_COLLISION,
        ctx,
    ):
        # Check ``isinstance(v, str)`` before membership testing so
        # unhashable values (lists/dicts) become a clean ValidationError
        # instead of a TypeError.
        bad = {
            f: v
            for f, v in bundle.items()
            if not isinstance(v, str) or v not in VALID_VALUES
        }
        if bad:
            ctx.error(
                _IssueCodes.SECONDARY_VALUE_INVALID,
                seg_path,
                f"segment_secondary[{seg!r}] has value(s) {bad!r} "
                f"outside the +/-/0 alphabet",
            )


def _assemble_inventory(
    cls: type[Inventory],
    raw_inv: _RawInventory,
    feature_table: _FeatureTable,
    segments_view: Mapping[str, Mapping[str, FeatureValue]],
    *,
    source: str | None = None,
) -> Inventory:
    """Final phase: collect metadata, canonicalise the inventory
    name, gather advisories, return the immutable
    :py:class:`Inventory`.

    Runs only after both per-field validators have completed
    without errors (the caller already raised
    :py:class:`ValidationError` on issues).
    """
    metadata = _collect_metadata(raw_inv)

    # Migrate legacy metadata keys in place so the in-memory Inventory
    # always uses the canonical name no matter how old the on-disk file
    # is. ``segment_secondary`` was ``vowel_secondary`` before obstruent
    # affricates joined vowel diphthongs in it, and a editor round-trip
    # persists the whole metadata mapping, so a pre-rename save (or an
    # edit of one) still carries the former. Doing it here, at the
    # single ingest funnel for both parse() and from_grid(), means no
    # downstream reader needs an old-key fallback.
    if "vowel_secondary" in metadata:
        metadata.setdefault("segment_secondary", metadata["vowel_secondary"])
        del metadata["vowel_secondary"]

    # Fold the two contour-metadata channels (``segment_secondary``
    # final-state bundles; ``segment_sequences`` per-feature value
    # sequences) onto the DECLARED feature names ONCE here, so contour
    # phases share the exact key namespace as primary bundles and
    # ``inventory.features``. The PHOIBLE producer and pre-existing
    # saves stored these keys folded to lowercase; remapping at this
    # single ingest funnel lets ``Inventory.sequences`` (the tier read
    # the engine and grouper consume) trust the keys instead of
    # rebuilding a fold map on every call, and removes a
    # normalise-then-denormalise round trip. A key that matches no
    # declared feature is dropped: an undeclared key has no declared
    # feature to index, so the drop cannot silently mis-place a
    # contour; it only refuses to invent a feature the inventory never
    # declared (the declared set IS the query surface, the parser
    # analog of the engine's asserted-zero-vs-source-silence note).
    # Values keep their stored form: secondary bundles pass through
    # untouched, sequences become verbatim string tuples.
    secondary = metadata.get("segment_secondary")
    sequences = metadata.get("segment_sequences")
    if isinstance(secondary, Mapping) or isinstance(sequences, Mapping):
        declared_by_canonical = {
            normalize_feature_key(name): name for name in feature_table.names
        }
    if isinstance(secondary, Mapping):
        metadata["segment_secondary"] = _fold_onto_declared(
            secondary,
            declared_by_canonical,
            lambda v: v,
            channel="segment_secondary",
            collision_code=_IssueCodes.SECONDARY_FEATURE_COLLISION,
            source=source,
        )
    if isinstance(sequences, Mapping):
        folded_seqs = _fold_onto_declared(
            sequences,
            declared_by_canonical,
            lambda seq: tuple(str(v) for v in seq),
            channel="segment_sequences",
            collision_code=_IssueCodes.SEQUENCE_FEATURE_COLLISION,
            source=source,
        )
        prefix = f"{source}: " if source else ""
        mismatch_issues: list[ValidationIssue] = []
        for seg, bundle in folded_seqs.items():
            primary = segments_view.get(seg)
            if primary is None:
                continue
            for feat, tier in bundle.items():
                onset_val = str(primary.get(feat, "0"))
                # Reject length-1 overrides that contradict the primary cell.
                # Multi-phase overrides whose onset differs from the primary
                # cell are intentionally tolerated here because tests like
                # test_prenasalized_affricate_reaches_the_multiset_despite_collapse
                # model sources whose collapsed primary bundle kept a later
                # phase instead of the onset.
                if len(tier) == 1 and tier[0] != onset_val:
                    mismatch_issues.append(
                        ValidationIssue(
                            code=_IssueCodes.SEQUENCE_ONSET_MISMATCH,
                            path=("metadata", "segment_sequences", seg, feat),
                            message=(
                                f"{prefix}segment_sequences[{seg!r}][{feat!r}]"
                                f" onset {tier[0]!r} does not match segment"
                                f" value {onset_val!r}"
                            ),
                        )
                    )
        if mismatch_issues:
            raise ValidationError(tuple(mismatch_issues))
        metadata["segment_sequences"] = folded_seqs

    # Inventory name is a display label, not a key, so policy is
    # lighter than segment/feature names: canonicalize and cap, but
    # skip the alias/collision/invisible-char checks. Length cap
    # protects the title bar and meta strip from a pasted paragraph.
    raw_name = metadata.get("name")
    canonical_name = (
        _canonicalize_name(raw_name) if isinstance(raw_name, str) else ""
    )
    if not canonical_name:
        canonical_name = "Untitled Inventory"
    if len(canonical_name) > MAX_NAME_LENGTH:
        canonical_name = canonical_name[:MAX_NAME_LENGTH]
    # Ensure name round-trips even when input had none, and that
    # on-disk metadata reflects the canonical form.
    metadata["name"] = canonical_name

    advisories: list[str] = []
    if len(segments_view) > ADVISORY_SEGMENT_THRESHOLD:
        advisories.append(
            f"unusually large inventory: {len(segments_view)} segments "
            f"(typical max ~{ADVISORY_SEGMENT_THRESHOLD})"
        )
    if len(feature_table.names) > ADVISORY_FEATURE_THRESHOLD:
        advisories.append(
            f"unusually large feature set: {len(feature_table.names)} "
            f"features (typical max ~{ADVISORY_FEATURE_THRESHOLD})"
        )
    for canonical_seg in segments_view:
        advisories.extend(_ipa_confusable_notes(canonical_seg))

    return cls(
        name=canonical_name,
        metadata=MappingProxyType(metadata),
        features=feature_table.names,
        segments=segments_view,
        advisories=tuple(advisories),
    )


def run_parse(
    cls: type[Inventory], raw: Any, *, source: str | None = None
) -> Inventory:
    """Orchestrate the four parsing phases. Single entry point
    :py:meth:`Inventory.parse` lazy-imports and calls.

    Collects every issue before raising so the caller can show them
    all. ``source`` is included in error messages when given,
    typically a file path, to disambiguate when the GUI is loading
    multiple inventories.
    """
    ctx = _ValidationContext(source=source)
    raw_inv = _decode_top_level(raw, ctx)
    if raw_inv is None:
        raise ValidationError(tuple(ctx.issues))

    feature_table = (
        _validate_features(raw_inv.features, ctx)
        if raw_inv.features is not None
        else _FeatureTable(
            names=(),
            declared=frozenset(),
            normalized_to_canonical={},
            invalid=True,
        )
    )
    segments_view = (
        _validate_segments(raw_inv.segments, feature_table, ctx)
        if raw_inv.segments is not None
        else MappingProxyType({})
    )

    _validate_contour_metadata(raw_inv, ctx)

    if ctx.has_errors:
        raise ValidationError(tuple(ctx.issues))

    return _assemble_inventory(
        cls, raw_inv, feature_table, segments_view, source=source
    )
