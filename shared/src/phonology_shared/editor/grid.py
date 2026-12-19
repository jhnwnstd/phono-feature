# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Portable inventory-editor grid logic. Owns the cell value
ladder (``0`` -> ``+`` -> minus -> ``0``), the display-vs-serialized
minus form (U+2212 vs ASCII hyphen-minus), and the snapshot path
that turns grid state into a validated :py:class:`Inventory`.
Shared by the desktop editor and the web editor.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import Any

from phonology_shared.chart.segment_classes import validate_class_caps
from phonology_shared.data.inventory import (
    VALID_VALUES,
    Inventory,
    ValidationError,
    canonicalize_feature_label,
    canonicalize_segment_label,
    normalize_feature_key,
    parse_inventory_json_text,
)
from phonology_shared.presentation.constants import MINUS_SIGN

# Display form of the negative cell value. U+2212 MATHEMATICAL MINUS
# SIGN, chosen for typographic symmetry with the plus glyph. The grid
# renders this; the on-disk JSON uses ASCII hyphen-minus instead.
# Aliased from the single escaped definition in
# ``presentation.constants`` so a look-alike substitution (U+2010,
# ASCII hyphen) cannot silently split the editor's minus from the
# analysis pane's minus.
MINUS_DISPLAY: str = MINUS_SIGN

# Serialized form. ASCII U+002D HYPHEN-MINUS, what every external
# tool (regex, jq, spreadsheets, code) expects to see in JSON values.
MINUS_SERIALIZED: str = "-"

# The value-cycle ladder, ``0`` -> ``+`` -> minus -> ``0``. Exposed
# as a read-only mapping so both the desktop editor and the web
# editor can drive the click-to-cycle behavior off the same data.
# Treat any value not in the ladder as a return to ``0``: the
# defensive default in :py:func:`cycle_value` and the fallback the
# web JS uses when looking up a cell with a drift-induced unknown
# value. Wrapped in :py:class:`MappingProxyType` so callers cannot
# mutate the singleton.
CYCLE_LADDER: Mapping[str, str] = MappingProxyType(
    {
        "0": "+",
        "+": MINUS_DISPLAY,
        MINUS_DISPLAY: "0",
    }
)

# Direct-entry keyboard shortcuts. Maps the typed character (the
# logical key, not a platform-specific scancode) to the cell value
# applied. Both the desktop (which translates ``Qt.Key.Key_N`` to
# the character) and the web (which reads ``event.key`` directly)
# look up this mapping so the shortcuts stay in lockstep.
#
# ``"0"`` is accepted alongside ``"3"`` because the zero key reads
# as "underspecified" intuitively. Both produce the same cell value.
VALUE_KEYS: Mapping[str, str] = MappingProxyType(
    {
        "1": "+",
        "2": MINUS_DISPLAY,
        "3": "0",
        "0": "0",
    }
)

# Cell-cursor navigation. Maps a logical key name to a (dr, dc)
# step in the grid. Three vocabularies are supported so users on
# different input habits all get a binding:
#
# * Arrows: ``ArrowUp`` / ``ArrowDown`` / ``ArrowLeft`` /
#   ``ArrowRight``. Match the JS ``event.key`` values directly; the
#   desktop translates them to ``Qt.Key.Key_Up`` etc. via the
#   wrapper in ``editor/window.py``.
# * Vim: h / j / k / l. Single chars; translate uppercase to the
#   matching ``Qt.Key.Key_<X>`` constant on the desktop.
# * Numpad: 4 / 5 / 6 / 8. Same translation rule.
#
# Kept in the shared mapping (rather than delegated to Qt's built-in
# ``QTableWidget`` navigation, which the web had no equivalent for)
# so both frontends stay in lockstep and a new binding lands once.
MOVE_KEYS: Mapping[str, tuple[int, int]] = MappingProxyType(
    {
        # Arrows.
        "ArrowUp": (-1, 0),
        "ArrowDown": (1, 0),
        "ArrowLeft": (0, -1),
        "ArrowRight": (0, 1),
        # Vim.
        "h": (0, -1),
        "j": (1, 0),
        "k": (-1, 0),
        "l": (0, 1),
        # Numpad.
        "4": (0, -1),
        "5": (1, 0),
        "6": (0, 1),
        "8": (-1, 0),
    }
)

# Maximum depth of the undo / redo stack. A typical editing session
# does not exceed a few dozen batches; the cap is generous enough
# that nobody hits it in practice and small enough that the stack
# cannot grow unbounded.
MAX_UNDO_DEPTH: int = 200


def cycle_value(current: str) -> str:
    """Return the next value in the ladder. Unknown inputs reset to ``0``."""
    return CYCLE_LADDER.get(current, "0")


def normalize_minus(value: str) -> str:
    """Fold the display minus to the serialized form. Idempotent.
    Cells may be written in either form depending on whether the
    user typed/clicked them or pasted them from another source; the
    save path always normalizes before validation.
    """
    return MINUS_SERIALIZED if value == MINUS_DISPLAY else value


def validate_new_segment_label(
    label: str,
    existing: Sequence[str],
    *,
    max_segments: int | None = None,
) -> str:
    """Return the canonical form of ``label`` after validating it
    for use as a new segment column.

    Canonical form is the same composition the inventory parser
    applies to incoming segment keys: NFC + strip + IPA folding
    (ASCII ``g``->``ɡ``, ``'``->``ʼ``). Both the candidate AND
    every entry in ``existing`` get canonicalised before the
    membership check; asymmetric normalisation lets add-time
    accept what save-time then rejects, with the error landing
    far from the offending input.

    Catches the failure modes the desktop user used to hit only at
    save time:

    * Empty after trim.
    * Duplicate of an existing segment after NFC normalization
      (e.g. "Café" precomposed vs "Café" decomposed).
    * Duplicate of an existing segment after IPA folding
      (ASCII ``"g"`` vs IPA ``"ɡ"``).
    * Inventory has reached ``max_segments`` (per
      :py:data:`limits.MAX_SEGMENTS`); caller passes the cap so this
      module stays independent of the limits module.

    Raises :py:class:`ValueError` with user-facing wording. Shared
    with the web editor so both frontends produce identical
    error messages.
    """
    if not label.strip():
        raise ValueError("Segment label is empty.")
    canonical = canonicalize_segment_label(label)
    if not canonical:
        raise ValueError("Segment label is empty.")
    existing_canonical = {canonicalize_segment_label(e) for e in existing}
    if canonical in existing_canonical:
        raise ValueError(f"Segment '{canonical}' already exists.")
    if max_segments is not None and len(existing) >= max_segments:
        raise ValueError(
            f"Cannot add segment: limit of {max_segments} reached."
        )
    return canonical


def validate_new_feature_label(
    label: str,
    existing: Sequence[str],
    *,
    max_features: int | None = None,
) -> str:
    """Return the canonical form of ``label`` after validating it
    for use as a new feature row.

    Canonical form is NFC + strip; no IPA folding (features are
    typographic labels, not phonetic symbols). Both candidate and
    existing are canonicalised before the membership check, same
    as :py:func:`validate_new_segment_label`.

    Catches empty, NFC-duplicate, and over-cap inputs at add-time
    so the error message lands at the input field rather than at
    save-time.
    """
    if not label.strip():
        raise ValueError("Feature label is empty.")
    canonical = canonicalize_feature_label(label)
    if not canonical:
        raise ValueError("Feature label is empty.")
    existing_canonical = {canonicalize_feature_label(e) for e in existing}
    if canonical in existing_canonical:
        raise ValueError(f"Feature '{canonical}' already exists.")
    # Also catch alias collisions (e.g. ``voice`` / ``voiced`` when
    # ``Voice`` is present) so add-time rejects what Inventory.parse
    # would later refuse at save-time with AliasCollisionError.
    norm_new = normalize_feature_key(canonical)
    for existing_feat in existing:
        if normalize_feature_key(existing_feat) == norm_new:
            raise ValueError(
                f"Feature '{canonical}' collides with existing feature "
                f"'{existing_feat}'."
            )
    if max_features is not None and len(existing) >= max_features:
        raise ValueError(
            f"Cannot add feature: limit of {max_features} reached."
        )
    return canonical


def confirm_remove_segment_prompt(seg: str) -> str:
    """Return the user-facing confirmation message for removing a
    segment column. Shared with the web editor so the wording stays
    in sync across frontends. The desktop wraps this in
    :py:class:`QMessageBox.Question`; the web wraps it in
    :py:func:`window.confirm`.
    """
    return f"Remove segment '{seg}'?"


def confirm_remove_feature_prompt(feat: str) -> str:
    """Return the user-facing confirmation message for removing a
    feature row. Same shape as
    :py:func:`confirm_remove_segment_prompt`.
    """
    return f"Remove feature '{feat}'?"


def _is_valid_contour_tier(tier: Any) -> bool:
    """True when ``tier`` is a non-empty list/tuple over ``VALID_VALUES``.

    Guards :py:func:`_reconcile_contour_metadata` so malformed tiers
    (nested lists, empty lists, non-alphabet tokens) pass through to
    :py:meth:`Inventory.parse` untouched instead of being silently
    dropped or causing a ``TypeError``.
    """
    return (
        isinstance(tier, (list, tuple))
        and bool(tier)
        and all(isinstance(v, str) and v in VALID_VALUES for v in tier)
    )


def _is_valid_secondary_bundle(bundle: Mapping[str, Any]) -> bool:
    """True when every value in ``bundle`` is a valid feature string."""
    return all(
        isinstance(v, str) and v in VALID_VALUES for v in bundle.values()
    )


def _reconcile_contour_metadata(
    metadata: Mapping[str, Any],
    features: Sequence[str],
    segments: Mapping[str, Mapping[str, str]],
) -> dict[str, Any]:
    """Reconcile contour metadata after grid edits or deletions.

    Both editors carry loaded ``metadata`` (including PHOIBLE's
    ``segment_sequences`` and ``segment_secondary`` channels) through
    save/commit so unedited contour segments round-trip untouched.
    Without reconciliation, removing a segment or feature leaves
    orphaned entries behind, and editing a contour segment's cell
    leaves its old ``segment_sequences`` override shadowing the edit
    inside :py:meth:`Inventory.sequences` and the engine.

    Entries whose segment was removed, whose feature was removed, or
    whose sequence onset (index ``0``) no longer matches the grid cell
    are dropped from ``segment_sequences``. Unedited contour segments
    keep their exact metadata. When ``segment_sequences`` is present
    and valid for a segment, its ``segment_secondary`` entry is rebuilt
    as the full final-state offset bundle (``grid_bundle`` overridden
    with each surviving multi-phase feature's final value), matching
    :py:func:`phonology_shared.editor.providers._offset_bundles` and
    :py:func:`phonology_shared.chart.vowels._apply_diphthong_secondary`.
    Deleting a key from a full ``segment_secondary`` bundle would turn
    that feature into ``"0"`` (underspecified) and misplace the
    diphthong's second endpoint on the vowel chart. If no multi-phase
    feature survives for that segment, its ``segment_secondary`` entry
    is dropped so it renders as a monophthong. Malformed values and
    colliding canonical keys are preserved so
    :py:meth:`Inventory.parse` still reports validation errors.
    """
    out = dict(metadata)
    raw_seqs = out.get("segment_sequences")
    raw_sec = out.get("segment_secondary")
    if not isinstance(raw_seqs, Mapping) and not isinstance(raw_sec, Mapping):
        return out

    canon_segs: dict[str, Mapping[str, str]] = {
        canonicalize_segment_label(seg): bundle
        for seg, bundle in segments.items()
    }
    declared_by_canon: dict[str, str] = {
        normalize_feature_key(feat): feat for feat in features
    }

    stale_pairs: set[tuple[str, str]] = set()
    surviving_contours: dict[str, dict[str, str]] = {}
    seq_collided_or_malformed: set[str] = set()
    if isinstance(raw_seqs, Mapping):
        cleaned_seqs: dict[str, Any] = {}
        seq_counts: dict[str, int] = {}
        for seg, seq_bundle in raw_seqs.items():
            if isinstance(seq_bundle, Mapping):
                c_seg = canonicalize_segment_label(str(seg))
                seq_counts[c_seg] = seq_counts.get(c_seg, 0) + 1
        for seg, seq_bundle in raw_seqs.items():
            if not isinstance(seq_bundle, Mapping):
                cleaned_seqs[str(seg)] = seq_bundle
                continue
            c_seg = canonicalize_segment_label(str(seg))
            if seq_counts.get(c_seg, 0) > 1:
                seq_collided_or_malformed.add(c_seg)
                cleaned_seqs[str(seg)] = seq_bundle
                continue
            grid_bundle = canon_segs.get(c_seg)
            if grid_bundle is None:
                continue
            kept_feats: dict[str, Any] = {}
            contours_for_seg: dict[str, str] = {}
            for feat, tier in seq_bundle.items():
                c_feat = normalize_feature_key(str(feat))
                declared_feat = declared_by_canon.get(c_feat)
                if declared_feat is None:
                    continue
                if not _is_valid_contour_tier(tier):
                    seq_collided_or_malformed.add(c_seg)
                    kept_feats[str(feat)] = tier
                    continue
                if grid_bundle.get(declared_feat, "0") != str(tier[0]):
                    stale_pairs.add((c_seg, c_feat))
                    continue
                kept_feats[str(feat)] = tier
                if len(tier) > 1:
                    contours_for_seg[declared_feat] = str(tier[-1])
            if kept_feats:
                cleaned_seqs[str(seg)] = kept_feats
            if c_seg not in seq_collided_or_malformed:
                surviving_contours[c_seg] = contours_for_seg
        if cleaned_seqs:
            out["segment_sequences"] = cleaned_seqs
        else:
            out.pop("segment_sequences", None)

    if isinstance(raw_sec, Mapping):
        cleaned_sec: dict[str, Any] = {}
        sec_counts: dict[str, int] = {}
        for seg, sec_bundle in raw_sec.items():
            if isinstance(sec_bundle, Mapping):
                c_seg = canonicalize_segment_label(str(seg))
                sec_counts[c_seg] = sec_counts.get(c_seg, 0) + 1
        for seg, sec_bundle in raw_sec.items():
            if not isinstance(sec_bundle, Mapping):
                cleaned_sec[str(seg)] = sec_bundle
                continue
            c_seg = canonicalize_segment_label(str(seg))
            if sec_counts.get(c_seg, 0) > 1:
                cleaned_sec[str(seg)] = sec_bundle
                continue
            grid_bundle = canon_segs.get(c_seg)
            if grid_bundle is None:
                continue
            if c_seg in surviving_contours and _is_valid_secondary_bundle(
                sec_bundle
            ):
                contours_for_seg = surviving_contours[c_seg]
                if contours_for_seg:
                    rebuilt = dict(grid_bundle)
                    rebuilt.update(contours_for_seg)
                    cleaned_sec[str(seg)] = rebuilt
                continue
            kept_sec: dict[str, Any] = {}
            for feat, val in sec_bundle.items():
                c_feat = normalize_feature_key(str(feat))
                if c_feat not in declared_by_canon:
                    continue
                if (c_seg, c_feat) in stale_pairs:
                    continue
                kept_sec[str(feat)] = val
            if kept_sec:
                cleaned_sec[str(seg)] = kept_sec
        if cleaned_sec:
            out["segment_secondary"] = cleaned_sec
        else:
            out.pop("segment_secondary", None)

    return out


def grid_to_inventory(
    *,
    name: str,
    features: Sequence[str],
    segments: Sequence[str],
    cells: Sequence[Sequence[str]],
    metadata: Mapping[str, Any] | None = None,
) -> Inventory:
    """Snapshot grid state as a validated :py:class:`Inventory`.

    ``cells`` is indexed as ``cells[feature_index][segment_index]``,
    mirroring the desktop's ``rows = features, cols = segments``
    layout. Each cell value may be in display form (U+2212) or
    serialized form (ASCII hyphen-minus); :py:func:`normalize_minus`
    folds both to the canonical form before validation.

    Every cell is kept, INCLUDING ``"0"``, so the per-segment bundle
    is fully dense. The bundled inventories are authored densely
    (every feature stated explicitly), so preserving ``"0"`` keeps a
    editor round-trip of a dense inventory byte-stable; the previous
    behavior stripped every ``"0"`` cell and turned a small edit into a
    large spurious diff. Absent and ``"0"`` remain equivalent on load
    (:py:meth:`Inventory.parse`), so a sparsely-authored file is merely
    inflated to dense form, never corrupted.

    ``metadata`` is forwarded to :py:meth:`Inventory.from_grid` so
    the caller can stamp provenance (e.g. ``feature_source``,
    ``feature_source_version``) onto the saved JSON. The ``name``
    key is always taken from the explicit argument.

    Routes through :py:meth:`Inventory.from_grid`, which funnels
    into :py:meth:`Inventory.parse`. Validation errors (unknown
    feature value, duplicate name after IPA folding, etc.) surface
    as :py:class:`ValidationError`; the function never produces a
    partially-built inventory.

    Raises :py:class:`ValueError` if the ``cells`` shape does not
    match the declared ``features`` and ``segments`` sizes.
    """
    n_features = len(features)
    n_segments = len(segments)
    if len(cells) != n_features:
        raise ValueError(
            f"cells has {len(cells)} rows, expected {n_features} "
            f"(one per feature)"
        )
    for r, row in enumerate(cells):
        if len(row) != n_segments:
            raise ValueError(
                f"cells row {r} has {len(row)} columns, "
                f"expected {n_segments} (one per segment)"
            )

    segments_dict: dict[str, dict[str, str]] = {}
    for c, seg in enumerate(segments):
        if seg in segments_dict:
            raise ValueError(f"Duplicate segment label: {seg!r}")
        feats: dict[str, str] = {}
        for r, feat in enumerate(features):
            feats[feat] = normalize_minus(cells[r][c])
        segments_dict[seg] = feats

    if metadata is not None:
        metadata = _reconcile_contour_metadata(
            metadata, features, segments_dict
        )

    inventory = Inventory.from_grid(
        name=name,
        features=list(features),
        segments=segments_dict,
        metadata=metadata,
    )
    enforce_class_caps(
        inventory.segments,
        sequences=normalized_sequences_for_inventory(inventory),
    )
    return inventory


def normalized_sequences_for_inventory(
    inventory: Inventory,
) -> dict[str, dict[str, tuple[str, ...]]] | None:
    """Return canonical-keyed per-segment sequences for ``inventory``,
    or ``None`` when the inventory carries no contour metadata.

    Matches :py:attr:`FeatureEngine._sequences_by_seg`'s key namespace
    so :py:func:`validate_class_caps` and
    :py:func:`~phonology_shared.chart.consonants.group_segments` agree
    on contour-encoded vowels and rising diphthongs.
    """
    raw_seqs = inventory.metadata.get("segment_sequences")
    raw_sec = inventory.metadata.get("segment_secondary")
    if not isinstance(raw_seqs, Mapping) and not isinstance(raw_sec, Mapping):
        return None
    canonical = {
        key: normalize_feature_key(key)
        for key in {
            k for bundle in inventory.segments.values() for k in bundle
        }
    }
    out: dict[str, dict[str, tuple[str, ...]]] = {}
    for seg in inventory.segments:
        raw = inventory.sequences(seg)
        out[seg] = {
            (
                canonical[f] if f in canonical else normalize_feature_key(f)
            ): tier
            for f, tier in raw.items()
        }
    return out


def enforce_class_caps(
    segments: Mapping[str, Mapping[str, str]],
    *,
    normalized: Mapping[str, dict[str, str]] | None = None,
    sequences: Mapping[str, Mapping[str, Sequence[str]]] | None = None,
) -> None:
    """Raise :py:class:`ValidationError` if ``segments`` exceeds the
    per-class hard caps (``MAX_VOWELS`` / ``MAX_CONSONANTS``).

    The single enforcement seam every "grid becomes an Inventory"
    path and every load path funnels through, so the desktop
    editor, the web editor, PHOIBLE materialization, and JSON
    opens all reject an over-class inventory with identical wording.
    Delegates the counting to
    :py:func:`phonology_shared.chart.segment_classes.validate_class_caps`
    (the classifier is the single source of "what is a vowel") and
    wraps the messages in the same exception type the structural
    parse validation raises, so callers need only one except clause.
    """
    messages = validate_class_caps(
        segments, normalized=normalized, sequences=sequences
    )
    if messages:
        raise ValidationError(tuple(messages))


def load_inventory_checked(path: str) -> Inventory:
    """Load a JSON inventory file and enforce the per-class caps.

    The single file-load seam for the desktop viewer and editor.
    ``Inventory.load`` caps the total segment count; the
    vowel/consonant split is feature-driven and lives one layer up
    (data must not import chart), so it is checked here. A future load
    route inherits the split check by calling this instead of
    :py:meth:`Inventory.load` directly. Both steps raise
    :py:class:`ValidationError`, so callers need one except clause.
    """
    inventory = Inventory.load(path)
    enforce_class_caps(
        inventory.segments,
        sequences=normalized_sequences_for_inventory(inventory),
    )
    return inventory


def parse_inventory_checked(json_text: str, source: str) -> Inventory:
    """Decode, structurally parse, and cap-check JSON inventory text.

    The in-memory-text counterpart to :py:func:`load_inventory_checked`
    (the web bridge's upload path reads text, not a file). The same
    decode entry point :py:meth:`Inventory.load` uses, so every route
    enforces the same JSON-level contract (duplicate keys, non-finite
    literals, syntax errors) and the same per-class caps.
    """
    raw = parse_inventory_json_text(json_text, source)
    inventory = Inventory.parse(raw, source=source)
    enforce_class_caps(
        inventory.segments,
        sequences=normalized_sequences_for_inventory(inventory),
    )
    return inventory


# Selection shape -----------------------------------------------------


class SelectionShapeKind(StrEnum):
    """Discrete shapes a cell selection can take.

    Used by both frontends to decide which remove-button to enable
    and to keep the "what counts as a single-column selection" rule
    in one place. The string values are wire-stable: do not rename
    without also updating the JS-side classifier and the
    :py:data:`SELECTION_SHAPE_REMOVE_TARGET` table below.

    StrEnum so existing literal-string call sites keep comparing
    equal while typed callers (mypy + the test suite) get a closed
    set: a typo in ``"single_colum"`` is now an attribute error
    instead of silently landing in ``IRREGULAR``.
    """

    EMPTY = "empty"
    SINGLE_CELL = "single_cell"
    SINGLE_COLUMN = "single_column"
    SINGLE_ROW = "single_row"
    FULL_GRID = "full_grid"
    RECTANGLE = "rectangle"
    IRREGULAR = "irregular"


# Module-level aliases kept so external imports of
# ``SELECTION_SHAPE_*`` keep resolving. Each is the enum member, not
# a bare string, so ``isinstance(x, SelectionShapeKind)`` is True at
# every call site.
SELECTION_SHAPE_EMPTY = SelectionShapeKind.EMPTY
SELECTION_SHAPE_SINGLE_CELL = SelectionShapeKind.SINGLE_CELL
SELECTION_SHAPE_SINGLE_COLUMN = SelectionShapeKind.SINGLE_COLUMN
SELECTION_SHAPE_SINGLE_ROW = SelectionShapeKind.SINGLE_ROW
SELECTION_SHAPE_FULL_GRID = SelectionShapeKind.FULL_GRID
SELECTION_SHAPE_RECTANGLE = SelectionShapeKind.RECTANGLE
SELECTION_SHAPE_IRREGULAR = SelectionShapeKind.IRREGULAR


@dataclass(frozen=True)
class SelectionShape:
    """Classification of a cell selection's structural shape.

    ``kind`` is a :py:class:`SelectionShapeKind` member. ``row`` and
    ``column`` are populated when the shape names a specific index
    (``SINGLE_CELL``, ``SINGLE_COLUMN``, ``SINGLE_ROW``); ``None``
    otherwise.
    """

    kind: SelectionShapeKind
    row: int | None = None
    column: int | None = None


def classify_selection(
    cells: Iterable[tuple[int, int]],
    num_rows: int,
    num_cols: int,
) -> SelectionShape:
    """Classify a set of ``(row, col)`` cells by structural shape.

    The contract:

    * No cells: ``empty``.
    * Exactly one cell: ``single_cell`` with ``row`` and ``column``.
    * Every cell in a single column (count == ``num_rows``):
      ``single_column`` with ``column``.
    * Every cell in a single row (count == ``num_cols``):
      ``single_row`` with ``row``.
    * Every cell in the grid: ``full_grid``.
    * A contiguous rectangle of more than one row AND more than
      one column: ``rectangle``.
    * Anything else: ``irregular``.

    Pure-Python and consumed by:

    * The desktop ``_on_selection_changed`` which uses the result
      to enable / disable the ``- Segment`` / ``- Feature`` buttons.
    * The web editor's selection helpers which mirror the same
      rules locally (per-click bridge calls would be too expensive
      on rapid shift+drag); the JS implementation must agree with
      this function. Test cases verify the contract here.
    """
    cells_set = {
        (r, c) for r, c in cells if 0 <= r < num_rows and 0 <= c < num_cols
    }
    n = len(cells_set)
    if n == 0:
        return SelectionShape(kind=SELECTION_SHAPE_EMPTY)
    if n == 1:
        ((r, c),) = cells_set
        # In a degenerate grid one selected cell IS a whole column (when
        # there is only one row) or a whole row (only one column), so it
        # must classify as such or the "- Segment" / "- Feature" buttons
        # never enable and a 1-feature or 1-segment inventory becomes
        # impossible to edit structurally. A genuine 1x1 grid stays a
        # single cell: removing its only segment/feature is not allowed.
        if num_rows == 1 and num_cols > 1:
            return SelectionShape(kind=SELECTION_SHAPE_SINGLE_COLUMN, column=c)
        if num_cols == 1 and num_rows > 1:
            return SelectionShape(kind=SELECTION_SHAPE_SINGLE_ROW, row=r)
        return SelectionShape(
            kind=SELECTION_SHAPE_SINGLE_CELL, row=r, column=c
        )
    cols = {c for _, c in cells_set}
    rows = {r for r, _ in cells_set}
    if num_rows > 0 and len(cols) == 1 and n == num_rows:
        return SelectionShape(
            kind=SELECTION_SHAPE_SINGLE_COLUMN, column=next(iter(cols))
        )
    if num_cols > 0 and len(rows) == 1 and n == num_cols:
        return SelectionShape(
            kind=SELECTION_SHAPE_SINGLE_ROW, row=next(iter(rows))
        )
    if num_rows > 0 and num_cols > 0 and n == num_rows * num_cols:
        return SelectionShape(kind=SELECTION_SHAPE_FULL_GRID)
    # Contiguous rectangle?
    r0, r1 = min(rows), max(rows)
    c0, c1 = min(cols), max(cols)
    expected = (r1 - r0 + 1) * (c1 - c0 + 1)
    if n == expected:
        return SelectionShape(kind=SELECTION_SHAPE_RECTANGLE)
    return SelectionShape(kind=SELECTION_SHAPE_IRREGULAR)


# Which remove button (if any) a given selection shape should
# enable. ``None`` means "no remove available". Shared with the web
# editor so a future shape (e.g. ``single_column`` allowing
# multi-column remove) lands once and propagates to both UIs.
SELECTION_SHAPE_REMOVE_TARGET: Mapping[SelectionShapeKind, str] = (
    MappingProxyType(
        {
            SelectionShapeKind.SINGLE_COLUMN: "segment",
            SelectionShapeKind.SINGLE_ROW: "feature",
        }
    )
)


def remove_target_for_shape(shape: SelectionShape) -> str | None:
    """Return ``"segment"``, ``"feature"``, or ``None`` for the
    given selection shape, per :py:data:`SELECTION_SHAPE_REMOVE_TARGET`.
    """
    return SELECTION_SHAPE_REMOVE_TARGET.get(shape.kind)


def header_highlight_for_selection(
    cells: Iterable[tuple[int, int]],
    num_rows: int,
    num_cols: int,
) -> tuple[frozenset[int], frozenset[int]]:
    """Which segment (column) and feature (row) headers to emphasize
    for the given cell selection: the editor "crosshair" that shows
    which segment and feature a selected value cell lines up with.

    Returns ``(columns, rows)`` of header indices to light. A column
    is lit when the selection touches it UNLESS the selection touches
    every column (then no single segment is singled out, so the
    segment axis stays quiet); a row is lit under the mirror rule.
    Consequences:

    * single cell: its one segment and its one feature.
    * rectangle: the segments and features it spans.
    * whole column (a segment): that segment only; the feature axis
      spans everything, so nothing on it is pinned.
    * whole row (a feature): that feature only.
    * whole grid or empty: neither axis is pinned, so nothing lights.

    Kept beside :py:func:`classify_selection` and mirrored inline in
    the web editor for the same reason (per-click bridge calls would
    be too costly on rapid shift+drag); the JS must agree, and a
    parity test pins it.
    """
    cols: set[int] = set()
    rows: set[int] = set()
    for r, c in cells:
        rows.add(r)
        cols.add(c)
    lit_cols = (
        frozenset()
        if num_cols > 0 and len(cols) >= num_cols
        else frozenset(cols)
    )
    lit_rows = (
        frozenset()
        if num_rows > 0 and len(rows) >= num_rows
        else frozenset(rows)
    )
    return lit_cols, lit_rows
