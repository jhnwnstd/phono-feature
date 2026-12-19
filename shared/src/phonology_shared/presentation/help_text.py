# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""User-facing help copy for the Segments and Features panes, shared by
both UIs.

Three click-to-open help windows. The ``SEGMENTS`` pane title explains
how to read the consonant and vowel displays at a general level. The
``Vowels`` chart title gives the specific feature-to-space placement
rules. The ``FEATURES`` pane title explains readout mode, the
feature-to-segment query, and strict versus underspecified matching.
Keeping the copy here makes it the single source of truth: the desktop
imports these constants directly, and ``web/scripts/build.py`` bakes
them into an inline ``application/json`` block the web reads (mirroring
the status-text relay), so the two frontends can never show different
wording.

The bodies are a conservative HTML subset (``<p>``, ``<b>``, ``<i>``,
``<br>``, ``<ul>``, ``<li>``) that renders identically in a Qt rich-text
widget and in the browser. Feature notation uses plain brackets
(``[-tense]``) so it needs no markup. The wording is grounded in the
actual heuristics:

* consonants: existential-reach routing (a contour segment renders in
  every manner group some phase of it reaches), manner grouping +
  place-ordering + size-driven breakout/merge, all from specified
  features (:mod:`phonology_shared.chart.consonants`);
* vowels: the height/backness/rounding inference and the low-vowel
  Near-open split (:mod:`phonology_shared.chart.vowels`), the Open-row
  slot assignment (:mod:`phonology_shared.chart.vowel_space_geometry.slots`);
* features: the readout badges, the feature-to-segment query, and strict
  versus underspecified matching
  (:mod:`phonology_shared.theory.feature_engine`), plus feature grouping
  and glossary links
  (:mod:`phonology_shared.presentation.feature_metadata`).
"""

from __future__ import annotations

#: Title of the ``SEGMENTS`` help window.
SEGMENTS_HELP_TITLE: str = "How to read the segment displays"

#: Body of the ``SEGMENTS`` help window.
SEGMENTS_HELP_HTML: str = (
    "<p>Click segments to inspect their features and natural class. "
    "Click empty space in either pane to switch between Segments mode "
    "and Features mode.</p>"
    "<ul>"
    "<li><b>Copy a symbol:</b> Right-click any segment in Segments mode "
    "to copy it to the clipboard. (Right-click copy is off in Features "
    "mode.)</li>"
    "<li><b>Show or hide groups:</b> Use the ⊟ button in the pane "
    "header to toggle whole segment classes and reclaim space.</li>"
    "<li><b>Multi-class segments:</b> A contour segment whose features "
    "change mid-segment appears in every group a phase of it matches. "
    "A small corner count badge shows how many groups display it, and "
    "selecting it in one group selects it everywhere.</li>"
    "</ul>"
    "<p><b>Consonants</b> are grouped by manner of articulation and "
    "ordered front-to-back by place. To keep large or tiny inventories "
    "readable, a group with enough members may split into sub-groups "
    "(such as sibilants from fricatives, or ejectives and implosives "
    "from plosives), while very small sub-groups fold back into their "
    "parent. Only the level of detail shifts; every segment stays in "
    "the group its features place it in.</p>"
    "<p><b>Vowels</b> are plotted by height, backness, and rounding "
    "(click the <i>Vowels</i> chart title for the placement rules). "
    "Segments whose specified features are incomplete or hard to place "
    "still stay visible in catch-all groups: <b>Contoids</b> below the "
    "consonant groups, and <b>Vocoids</b> below the vowel chart.</p>"
    "<p><i>Note:</i> This layout is a practical display aid, not a "
    "phonetic or theoretical analysis. It reads only each segment's "
    "specified features; it never infers features from a symbol, "
    "diacritic, or usual pronunciation.</p>"
)

#: Title of the ``Vowels`` help window.
VOWELS_HELP_TITLE: str = "How vowels are placed"

#: Body of the ``Vowels`` help window.
VOWELS_HELP_HTML: str = (
    "<p>Vowels are positioned from their specified features so similar "
    "vowels cluster together on the chart.</p>"
    "<p><b>Height (rows)</b> (tense, ATR, and RTR refine rows only "
    "when the inventory uses them, in that priority order):</p>"
    "<ul>"
    "<li>[+high, -low] → Close (or Near-close if [-tense], [-ATR], "
    "or [+RTR]).</li>"
    "<li>[-high, -low] → Mid ([+tense] or [+ATR] → Close-mid; "
    "[-tense], [-ATR], or [+RTR] → Open-mid).</li>"
    "<li>[-high, +low] → Open (or Near-open if [-tense], [-ATR], or "
    "[+RTR]).</li>"
    "</ul>"
    "<p><b>Backness (columns)</b></p>"
    "<ul>"
    "<li>[+front] → Front; [+back] → Back; [-front, -back] → "
    "Central.</li>"
    "<li>[-back] alone places a vowel in Front when the inventory has "
    "no [front] feature, and anchors centrally when it does.</li>"
    "</ul>"
    "<p><b>Rounding</b></p>"
    "<ul>"
    "<li>Unrounded on the left, rounded on the right. Unspecified "
    "sits in the center when the inventory has [round], and otherwise "
    "defaults to unrounded (left), unless [+labial] implies rounded."
    "</li>"
    "</ul>"
    "<p><b>Relative features</b> shift the base position (opposing "
    "features cancel out):</p>"
    "<ul>"
    "<li>[+raised] → up one row; [+lowered] → down one row.</li>"
    "<li>[+advanced] → one column forward; [+retracted] → one column "
    "back.</li>"
    "<li>[+centralized] → toward Central.</li>"
    "</ul>"
    "<p><b>Secondary features</b> (length, nasality, rhoticity, "
    "phonation, pharyngealization, tone) keep the same position:</p>"
    "<ul>"
    "<li>One contrast shares a split capsule (for example, oral/nasal "
    "<i>a / ã</i>).</li>"
    "<li>Two contrasts form a 2×2 capsule; more complex differences "
    "stack.</li>"
    "</ul>"
    "<p><b>Diphthongs</b> are listed below the vowel chart.</p>"
    "<p><i>Note:</i> Positions are a practical display aid from "
    "specified features, not exact phonetic coordinates. Missing or "
    "conflicting features are still placed as sensibly as possible.</p>"
)

#: Title of the ``FEATURES`` help window.
FEATURES_HELP_TITLE: str = "How to read and query features"

#: Body of the ``FEATURES`` help window.
FEATURES_HELP_HTML: str = (
    "<p>Use this pane to read features for selected segments or to "
    "query the inventory by feature. Click empty space in either pane "
    "to switch modes.</p>"
    "<p><b>Reading segments</b><br>Select one or more segments in the "
    "Segments pane to see their shared values. For example, selecting "
    "<i>p, b</i> shows <b>+LABIAL</b> (shared) and <b>±Voice</b> "
    "(split).</p>"
    "<ul>"
    "<li><b>+:</b> every selected segment is specified [+].</li>"
    "<li><b>−:</b> every selected segment is specified [-].</li>"
    "<li><b>±:</b> both [+] and [-] appear, either across selected "
    "segments or inside one contour segment (a prenasalized stop like "
    "<i>/mb/</i> is [+nasal] then [-nasal], so Nasal reads ± and "
    "matches either query).</li>"
    "<li><b>·:</b> unspecified across all selected segments, or a mix "
    "of one value and unspecified.</li>"
    "</ul>"
    "<p><b>Querying by feature</b><br>Click + or − on any feature to "
    "add it to the query. Matching segments highlight in the Segments "
    "pane.</p>"
    "<p><b>Natural class completion</b><br>When selected segments do "
    "not form a natural class under the current matching mode, the "
    "Segments pane marks the extra segments needed to complete the "
    "smallest natural class with a lighter fill and an accent-colored "
    "outline.</p>"
    "<p><b>Strict vs. underspecified matching (≈)</b><br>The ≈ button "
    "controls how unspecified features behave in queries:</p>"
    "<ul>"
    "<li><b>Strict (off):</b> [+F] and [-F] match only segments "
    "explicitly specified for that value.</li>"
    "<li><b>Underspecified (on):</b> unspecified or absent values "
    "match either [+F] or [-F]. Turning ≈ on also reveals features "
    "that are all-0 across the inventory so you can query them.</li>"
    "</ul>"
    "<p><b>Feature groups and names</b><br>Features are grouped as "
    "Major Class, Manner, Laryngeal, Place, Tongue-Root / Pharyngeal, "
    "and Prosodic (anything else appears under Other). Underlined "
    "feature names link to an external glossary definition.</p>"
)
