#!/usr/bin/env python3
# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Build the web app deploy artifact in ``web/dist/``.

Runnable locally (``python web/scripts/build.py``) and from the
Pages workflow. Output is what GitHub Pages publishes verbatim.

Pipeline (see ``main`` for the exact call order):

1. ``bake_panphon_table`` / ``bake_phoible_tables`` refresh the
   generated JSON snapshots in shared/ before the mirror step.
2. ``copy_shared_sources``    phonology_shared/* -> dist/shared/
3. ``copy_static_assets``     index.html / style.css / main.js +
                              api.py -> dist/
4. ``generate_theme_css``     palette.py -> dist/theme.css
5. ``generate_layout_css``    layout.py -> dist/layout.css
6. ``copy_inventories``       desktop/inventories/*.json -> dist/
7. ``write_python_bundle``    dist/shared/* + api.py ->
                              python_bundle.zip (loose copies removed)
8. ``copy_phoible_data_asset`` / ``copy_phoible_index_asset`` /
   ``copy_ipa_font_asset`` ship the lazy-loaded static assets.
9. ``write_bootstrap``        default render summary -> bootstrap.json
10. ``hash_assets``           content-hash filenames + manifest +
                              index.html rewrite
11. ``write_service_worker``  sw.js template -> dist/sw.js
12. ``write_pages_no_jekyll`` dist/.nojekyll

The full ``phonology_shared`` package (data / theory / chart /
presentation / editor) is mirrored under ``dist/shared/`` and
mounted into Pyodide's FS at runtime via zipimport. No wheel
build, no micropip install.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import re
import shutil
import subprocess
import sys
import zipfile
from html import escape as html_escape
from pathlib import Path
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
WEB_DIR = REPO_ROOT / "web"
DIST = WEB_DIR / "dist"
SHARED_SRC = REPO_ROOT / "shared" / "src"
SHARED_PKG = SHARED_SRC / "phonology_shared"
DATA_DIR = SHARED_PKG / "data"
PRESENTATION_DIR = SHARED_PKG / "presentation"
EDITOR_DIR = SHARED_PKG / "editor"
INVENTORIES = REPO_ROOT / "desktop" / "inventories"

# Make the shared source tree importable as a normal package so the
# ``spec_from_file_location`` side-loads below can transitively
# import their siblings (``editor/setup.py`` imports
# ``phonology_shared.data.limits.MAX_NAME_LENGTH`` at module load).
# CI runs this script against a bare interpreter where nothing is
# pip-installed, so we feed sys.path directly rather than relying on
# the workspace's editable install.
if str(SHARED_SRC) not in sys.path:
    sys.path.insert(0, str(SHARED_SRC))


def clean_dist() -> None:
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)


def bake_panphon_table() -> None:
    """Refresh the PanPhon-lookup JSON snapshot in shared/.

    Writes to ``shared/.../editor/_panphon_table.generated.json``. The
    shared/ mirror step below picks it up so the lookup provider in the
    Pyodide bundle finds it via importlib.resources at runtime.

    When ``panphon`` is not installed (typical on a fresh CI runner), we
    warn, leave any stale snapshot in place, and continue. The
    LookupProvider registry drops the entry so the dialog falls back to
    static presets instead of crashing.
    """
    print("Baking PanPhon lookup table...")
    bake_script = WEB_DIR / "scripts" / "bake_panphon.py"
    module = _load_module(bake_script, "bake_panphon")
    try:
        table = module.bake_table()
    except ImportError as exc:
        print(
            f"  WARNING: panphon not installed ({exc}); "
            "lookup provider will be unavailable in the web bundle."
        )
        return
    out_path = SHARED_PKG / "editor" / "_panphon_table.generated.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("w", encoding="utf-8") as f:
        json.dump(table, f, ensure_ascii=False)
        f.write("\n")
    n_seg = len(table["segments"])
    size_kb = out_path.stat().st_size / 1024
    print(f"  baked {n_seg} segments ({size_kb:.1f} KB) -> {out_path.name}")


def bake_phoible_tables() -> None:
    """Refresh the PHOIBLE snapshots in shared/.

    Reads the vendored ``phoible.csv.gz`` under
    ``web/scripts/phoible_cache/`` and writes two JSON files:

    * ``_phoible_index.generated.json`` -> shared/.../editor/
      (language list + inventory descriptors)
    * ``_phoible_data.generated.json`` -> shared/.../editor/
      (the larger per-segment feature payload)

    Both files get written into shared/ here so the desktop install
    picks them up via ``importlib.resources``. On the web both are
    externalized as separate static assets under ``web/dist/`` and
    lazy-loaded on first PHOIBLE click to keep the cold path cheap and
    the precached bundle small. :py:func:`write_python_bundle` opts both
    files out of the zip; :py:func:`copy_phoible_data_asset` and
    :py:func:`copy_phoible_index_asset` copy them to ``dist/``.

    When the vendored cache is missing (a stripped clone, a dev
    override), the bake warns and continues. The registry drops the
    PHOIBLE provider so the dialog falls back to PanPhon / static
    presets without crashing.
    """
    print("Baking PHOIBLE inventory tables...")
    bake_script = WEB_DIR / "scripts" / "bake_phoible.py"
    module = _load_module(bake_script, "bake_phoible")
    try:
        index, data, stats = module.bake_tables()
    except FileNotFoundError as exc:
        print(
            f"  WARNING: PHOIBLE cache missing ({exc}); "
            "PHOIBLE provider will be unavailable in the web bundle."
        )
        return
    out_index = SHARED_PKG / "editor" / "_phoible_index.generated.json"
    out_data = SHARED_PKG / "editor" / "_phoible_data.generated.json"
    out_index.parent.mkdir(parents=True, exist_ok=True)
    for path, payload in ((out_index, index), (out_data, data)):
        with path.open("w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False)
            f.write("\n")
    idx_kb = out_index.stat().st_size / 1024
    data_kb = out_data.stat().st_size / 1024
    print(
        f"  baked {stats['language_count']} languages / "
        f"{stats['inventory_count']} inventories "
        f"(index {idx_kb:.0f} KB, data {data_kb:.0f} KB)"
    )


def copy_shared_sources() -> None:
    """Mirror the whole ``phonology_shared`` package into
    ``dist/shared/phonology_shared/`` so the bundle can zipimport every
    submodule under the canonical dotted path.
    """
    print("Copying shared package source...")
    target_pkg = DIST / "shared" / "phonology_shared"
    if target_pkg.exists():
        shutil.rmtree(target_pkg)
    shutil.copytree(SHARED_PKG, target_pkg)
    for pycache in target_pkg.rglob("__pycache__"):
        shutil.rmtree(pycache, ignore_errors=True)
    py_files = sorted(target_pkg.rglob("*.py"))
    print(f"  {len(py_files)} .py files in shared/phonology_shared/")


def _strip_css_comments(css: str) -> str:
    """Drop ``/* */`` comments and redundant whitespace from CSS for the
    dist copy.

    ``style.css`` is the hand-written source of truth and carries ~52 KB of
    explanatory comments (over half the file). They are pure overhead on the
    wire, so the dist copy ships without them while the committed source keeps
    them. CSS comments cannot nest and CSS has no line comments, so a single
    non-greedy strip is safe; the source has no ``/*`` inside ``url()`` or
    ``content`` strings (asserted by the build's own re-parse staying valid).
    Collapsing whitespace outside quotes preserves ``calc()`` operator spacing
    while trimming indentation and spaces around punctuation.
    """
    no_comments = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    collapsed = re.sub(r"\s+", " ", no_comments)
    collapsed = re.sub(r"\s*([{};,])\s*", r"\1", collapsed)
    collapsed = re.sub(r";}", "}", collapsed)
    return collapsed.strip()


def copy_static_assets() -> None:
    """Copy index.html, CSS, JS, and api.py to the dist root.

    ``api.py`` lives at ``web/src/phonology_web/api.py`` on disk so
    the bridge is a normal workspace package, but the Pyodide
    bundle still mounts it at the bundle root as ``api.py``
    (``main.js`` does ``pyodide.pyimport("api")``).

    ``main.js`` is the ES module entry point; the modules it imports
    live in ``web/js/`` and ship as a directory beside it. They are
    copied verbatim (no bundler) because ``index.html`` loads the
    entry with ``<script type="module">``, so the browser resolves
    the graph itself.
    """
    print("Copying static assets...")
    for name in ("index.html", "main.js"):
        shutil.copy(WEB_DIR / name, DIST / name)
    shutil.copytree(WEB_DIR / "js", DIST / "js")
    n_mods = len(list((DIST / "js").glob("*.js")))
    print(f"  main.js + {n_mods} modules in js/")
    # style.css ships comment-stripped: ~91 KB -> ~39 KB raw (-21 KB gzip).
    src_css = (WEB_DIR / "style.css").read_text(encoding="utf-8")
    min_css = _strip_css_comments(src_css)
    (DIST / "style.css").write_text(min_css, encoding="utf-8")
    print(
        f"  style.css minified: {len(src_css) // 1024} KB -> "
        f"{len(min_css) // 1024} KB (comments stripped)"
    )
    shutil.copy(WEB_DIR / "src" / "phonology_web" / "api.py", DIST / "api.py")
    # SEO/social static files ship UNHASHED at stable URLs: the canonical
    # page, the Open Graph card, and the sitemap are all referenced by
    # absolute URL (in index.html's head and by external crawlers), so a
    # per-build content hash would rot those references. Copied verbatim;
    # hash_assets does not touch files it doesn't explicitly rename.
    for name in ("og-image.png", "sitemap.xml"):
        src = WEB_DIR / name
        if src.exists():
            shutil.copy(src, DIST / name)
    # The Pages deploy distributes copies of the software to every
    # visitor, so the license's Notices clause applies to the site
    # itself: ship the terms and the Required Notice with it. Unhashed
    # so the statusbar link and any bookmark stay stable across
    # deploys; the auto-globbed service-worker manifest precaches them
    # like every other dist file, so offline users retain the terms.
    for name in ("LICENSE", "NOTICE"):
        shutil.copy(REPO_ROOT / name, DIST / name)


def copy_inventories() -> None:
    """Bundle every inventory found in ``desktop/inventories/`` and
    emit a manifest. Both are read by main.js at runtime; adding a
    new JSON to ``desktop/inventories/`` makes it appear in the dropdown
    on the next build.

    Files ``.gitignore`` excludes are skipped so local-only test
    inventories don't leak into the deploy when CI builds.
    """
    print("Copying bundled inventories...")
    out = DIST / "inventories"
    out.mkdir(parents=True, exist_ok=True)
    manifest: list[dict[str, str]] = []
    skipped_private: list[str] = []
    skipped_gitignored: list[str] = []
    candidates: list[Path] = []
    for inv in INVENTORIES.glob("*.json"):
        # Underscore-prefixed siblings (e.g. ``_schema.json``) are
        # metadata that lives alongside the inventories but isn't
        # itself an inventory; the desktop dropdown applies the same
        # filter in ``InventoryDirController``.
        if inv.name.startswith("_"):
            skipped_private.append(inv.name)
            continue
        if _is_gitignored(inv):
            skipped_gitignored.append(inv.name)
            continue
        candidates.append(inv)
    # Order the dropdown via the shared key (Hayes default first, then
    # any other Hayes, then alphabetical by label) so the web manifest
    # and the desktop combo list inventories identically.
    constants = _load_constants_module()
    labeled = [(inv, _inventory_label(inv)) for inv in candidates]
    labeled.sort(
        key=lambda il: constants.inventory_sort_key(il[0].name, il[1])
    )
    for inv, label in labeled:
        shutil.copy(inv, out / inv.name)
        manifest.append({"file": f"inventories/{inv.name}", "label": label})
    (DIST / "inventories.json").write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
    )
    print(f"  manifest: {len(manifest)} inventories")
    if skipped_private:
        print(f"  skipped (private): {', '.join(skipped_private)}")
    if skipped_gitignored:
        print(f"  skipped (gitignored): {', '.join(skipped_gitignored)}")


def _is_gitignored(path: Path) -> bool:
    """Whether git would ignore ``path``. Returns False if git is
    unavailable or this isn't a checkout, which is the right
    default for CI / tarball installs: ship everything.
    """
    result = subprocess.run(
        ["git", "check-ignore", "-q", str(path)],
        cwd=REPO_ROOT,
        capture_output=True,
    )
    # 0 = ignored, 1 = not ignored, anything else = git error.
    return result.returncode == 0


def _inventory_label(path: Path) -> str:
    """Display label for the dropdown. Reads ``metadata.name`` (or
    top-level ``name``) from the JSON, then delegates to the shared
    helper so desktop runtime and web build agree byte-for-byte.
    """
    metadata_name: str | None = None
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        meta = raw.get("metadata", {})
        candidate = meta.get("name") or raw.get("name")
        if isinstance(candidate, str):
            metadata_name = candidate
    except (json.JSONDecodeError, OSError):
        pass
    label = _load_inventory_setup_module().inventory_display_label(
        fname=path.name, metadata_name=metadata_name
    )
    return str(label)


def generate_theme_css() -> None:
    """Emit ``theme.css`` from palette.LIGHT / palette.DARK / COLORBLIND_*
    so the same color values drive both desktop chrome and web CSS
    variables. Edits to palette.py propagate to both on the next build.

    Two perpendicular axes drive variant selection:
      * ``html[data-theme="dark"]``: dark theme overrides.
      * ``html[data-cb="on"]``: colorblind-friendly palette.
    The colorblind-dark variant is keyed on both attributes so the
    most-specific selector wins regardless of attribute order.
    """
    print("Generating theme.css from palette.py...")
    palette = _load_palette_module()

    def block(selector: str, table: dict[str, str]) -> list[str]:
        out = [f"{selector} {{"]
        for key, value in table.items():
            out.append(f"  --{_css_var_name(key)}: {value};")
        # Bake the class-state verdict mapping as additional CSS
        # variables so style.css doesn't have to repeat the
        # verdict-to-palette-role decision. The helper is the
        # single source of truth for the mapping; the resolved
        # hex values come from this palette table.
        for state in ("natural", "not_natural"):
            keys = palette.class_state_palette_keys(state)
            assert keys is not None  # non-neutral states always map
            fg_key, bg_key = keys
            out.append(
                f"  --class-state-{_css_var_name(state)}-fg:"
                f" {table[fg_key]};"
            )
            out.append(
                f"  --class-state-{_css_var_name(state)}-bg:"
                f" {table[bg_key]};"
            )
        out.append("}")
        return out

    lines: list[str] = [
        "/* SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0",
        " * Required Notice: Copyright 2026 John Winstead,",
        " * https://github.com/jhnwnstd/phono-feature */",
        "/* AUTO-GENERATED from shared/src/phonology_shared/presentation/palette.py",
        " * by web/scripts/build.py. Do not edit by hand. */",
    ]
    lines.extend(block(":root", palette.LIGHT))
    lines.append("")
    lines.extend(block('html[data-theme="dark"]', palette.DARK))
    lines.append("")
    lines.extend(block('html[data-cb="on"]', palette.COLORBLIND_LIGHT))
    lines.append("")
    lines.extend(
        block(
            'html[data-cb="on"][data-theme="dark"]',
            palette.COLORBLIND_DARK,
        )
    )
    lines.append("")
    (DIST / "theme.css").write_text("\n".join(lines))
    print(
        f"  {len(palette.LIGHT)} standard tokens, "
        f"{len(palette.COLORBLIND_LIGHT)} colorblind tokens per theme"
    )


def _css_var_name(palette_key: str) -> str:
    """``tag_blue_text`` -> ``tag-blue-text``."""
    return palette_key.replace("_", "-").lower()


def _load_module(
    path: Path, mod_name: str, *, register: bool = False
) -> ModuleType:
    """Side-load a single shared module file directly, outside the
    package layout (the build runs against a bare interpreter in CI,
    so a normal import would fail).

    ``register=True`` inserts the module into ``sys.modules`` BEFORE
    ``exec`` so a ``@dataclass`` defined in it can resolve its own
    ``__module__`` (e.g. ``RegionConstraint`` validating its annotated
    fields at class creation).
    """
    spec = importlib.util.spec_from_file_location(mod_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"could not load {path}")
    module = importlib.util.module_from_spec(spec)
    if register:
        sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


def _load_palette_module() -> ModuleType:
    """``palette.py`` (theme colors), without the desktop GUI package."""
    return _load_module(PRESENTATION_DIR / "palette.py", "_palette")


def _load_layout_module() -> ModuleType:
    """``layout.py``, baked into the layout CSS by
    ``generate_layout_css``. Registered so its ``@dataclass`` fields
    validate at class creation."""
    return _load_module(
        PRESENTATION_DIR / "layout.py", "_layout", register=True
    )


def _load_constants_module() -> ModuleType:
    """``constants.py`` (the FONT_SIZE_* ladder), for
    ``generate_layout_css``."""
    return _load_module(
        PRESENTATION_DIR / "constants.py", "_constants", register=True
    )


def _load_chart_style_module() -> ModuleType:
    """``chart_style.py`` (vowel-chart visual policy). Preloads its
    ``constants`` + ``layout`` deps under their package import names so
    its top-level imports resolve in the bare-CI interpreter.
    """
    constants_mod = _load_constants_module()
    layout_mod = _load_layout_module()
    sys.modules["phonology_shared.presentation.constants"] = constants_mod
    sys.modules["phonology_shared.presentation.layout"] = layout_mod
    return _load_module(
        PRESENTATION_DIR / "chart_style.py", "_chart_style", register=True
    )


def _load_inventory_setup_module() -> ModuleType:
    """``setup.py``: shared dialog strings (``SETUP_DIALOG_TITLE``,
    ``SETUP_NAME_PLACEHOLDER``) the HTML bake substitutes into
    ``index.html``."""
    return _load_module(EDITOR_DIR / "setup.py", "_inv_setup", register=True)


def _build_limits_payload() -> dict[str, int]:
    """Bake the engine's hard caps into a flat dict the web JS
    consumes pre-bridge.

    The web upload pre-check at ``main.js`` needs the same
    ``MAX_INVENTORY_FILE_BYTES`` the engine enforces post-bridge
    (otherwise a 20 MB file would pass the JS gate then fail in
    Pyodide with a confusing generic error). Same drift-prevention
    pattern as the status-text bake: emit once from Python, read
    once in JS, no hand-maintained literal.

    Loads ``limits.py`` directly from the engine source tree (same
    pattern as ``_load_palette_module``/``_load_layout_module``) so
    the build script doesn't depend on the engine being installed
    as a package. CI runs ``python web/scripts/build.py`` against a
    bare interpreter; only the standard library is available.
    """
    limits_path = DATA_DIR / "limits.py"
    module = _load_module(limits_path, "_limits")
    # PHOIBLE preview cap: how many IPA glyphs the picker preview
    # shows before truncating with a "+N more" hint. Baked here so
    # the bridge (api.phoible_preview_inventory) and the JS picker
    # render share the same number.
    from phonology_shared.editor.phoible_provider import (
        PHOIBLE_PREVIEW_SEGMENT_LIMIT,
    )

    # Feature-pane compact-density threshold (also drives the
    # desktop's set_compact toggle). Active feature count >= this
    # value switches the feature panel to a denser row stride so
    # high-feature inventories fit without scroll. Single source
    # so the desktop's import and the JS bridge consumer agree.
    layout_mod = _load_layout_module()
    return {
        "max_features": module.MAX_FEATURES,
        "max_segments": module.MAX_SEGMENTS,
        # Per-class caps for the web editor's live counter; the
        # bridge enforces them too, so the JS read is display-only.
        "max_vowels": module.MAX_VOWELS,
        "max_consonants": module.MAX_CONSONANTS,
        "max_name_length": module.MAX_NAME_LENGTH,
        "max_inventory_file_bytes": module.MAX_INVENTORY_FILE_BYTES,
        "phoible_preview_segment_limit": PHOIBLE_PREVIEW_SEGMENT_LIMIT,
        "feat_compact_threshold": layout_mod.FEAT_COMPACT_THRESHOLD,
    }


def _build_help_text_payload() -> dict[str, dict[str, str]]:
    """Bake the Segments-pane help windows (title + HTML body) from
    ``help_text.py`` so the web reads the SAME copy the desktop imports
    directly. Keyed by topic: ``segments`` and ``features`` (the pane
    titles) and ``vowels`` (the chart title)."""
    module = _load_module(
        PRESENTATION_DIR / "help_text.py", "_build_help_text"
    )
    return {
        "segments": {
            "title": module.SEGMENTS_HELP_TITLE,
            "html": module.SEGMENTS_HELP_HTML,
        },
        "vowels": {
            "title": module.VOWELS_HELP_TITLE,
            "html": module.VOWELS_HELP_HTML,
        },
        "features": {
            "title": module.FEATURES_HELP_TITLE,
            "html": module.FEATURES_HELP_HTML,
        },
    }


def _build_status_text_payload() -> dict[str, str]:
    """Bake the status-bar messages for every :py:class:`Mode` from
    ``mode_logic.mode_status_text`` into a flat dict.

    The web app's pre-bridge fallback (and the post-bridge cache)
    both consume this payload, so the Python helper is the single
    source of truth and the JS literal ``STATUS_TEXT`` it replaces
    can no longer drift.

    Registers the module in ``sys.modules`` before iterating
    ``Mode`` because :py:class:`enum.StrEnum`'s iteration helpers
    look up the defining module by name and would otherwise hit
    ``AttributeError`` on the temporary spec-loaded module.
    """
    mode_logic_path = PRESENTATION_DIR / "mode_logic.py"
    module_name = "_build_mode_logic"
    # Load inside the try (register=True; see the docstring above) so
    # the finally below still pops the temporary module from
    # sys.modules even if exec_module raises.
    try:
        module = _load_module(mode_logic_path, module_name, register=True)
        payload: dict[str, str] = {
            str(member): module.mode_status_text(member, has_engine=True)
            for member in module.Mode
        }
        # ``no_engine`` is the message shown before any inventory
        # loads; the bridge isn't even attached yet so the web
        # definitely needs it baked at build time. Keyed separately
        # so JS reads it without ambiguity with the per-mode keys.
        payload["no_engine"] = module.mode_status_text(
            module.Mode.SEG_TO_FEAT, has_engine=False
        )
        # Other user-visible strings the JS would otherwise
        # hardcode. Each one is the exact value the desktop renders
        # via its own ``mode_logic`` call; baking here makes the
        # Python helper the single source.
        payload["clipboard_copy_template"] = (
            module.CLIPBOARD_COPY_MESSAGE_TEMPLATE
        )
        payload["validation_report_heading"] = module.VALIDATION_REPORT_HEADING
        payload["load_failed_template"] = module.LOAD_FAILED_TEMPLATE
        payload["inventory_loaded_template"] = module.INVENTORY_LOADED_TEMPLATE
        payload["theme_to_dark"] = module.theme_toggle_tooltip(is_dark=False)
        payload["theme_to_light"] = module.theme_toggle_tooltip(is_dark=True)
        payload["theme_glyph_dark"] = module.theme_toggle_glyph(is_dark=True)
        payload["theme_glyph_light"] = module.theme_toggle_glyph(is_dark=False)
        payload["palette_to_colorblind"] = module.palette_toggle_tooltip(
            is_colorblind=False
        )
        payload["palette_to_standard"] = module.palette_toggle_tooltip(
            is_colorblind=True
        )
        # Editor status templates. JS substitutes {seg}/{feat}/{n}/
        # {plural} locally because those values originate in JS state.
        payload["undo_nothing_message"] = module.UNDO_NOTHING_MESSAGE
        payload["redo_nothing_message"] = module.REDO_NOTHING_MESSAGE
        payload["undid_template"] = module.UNDID_TEMPLATE
        payload["redid_template"] = module.REDID_TEMPLATE
        payload["added_segment_template"] = module.ADDED_SEGMENT_TEMPLATE
        payload["removed_segment_template"] = module.REMOVED_SEGMENT_TEMPLATE
        payload["added_feature_template"] = module.ADDED_FEATURE_TEMPLATE
        payload["removed_feature_template"] = module.REMOVED_FEATURE_TEMPLATE
        # Editor cell-value glyphs. U+2212 (display) vs U+002D
        # (serialized). The JS used to declare these as literals;
        # baking from phonology_shared.editor.grid makes the Python
        # constants the single source.
        from phonology_shared.editor.grid import (
            MINUS_DISPLAY,
            MINUS_SERIALIZED,
        )

        payload["minus_display"] = MINUS_DISPLAY
        payload["minus_serialized"] = MINUS_SERIALIZED
        # Empty-state hints. Same SSOT pattern: the desktop reads the
        # constant by import, the web reads via this status-text bake.
        from phonology_shared.presentation.constants import (
            DEFAULT_INVENTORY_STEM,
            EMPTY_NATURAL_CLASS_HINT,
            EMPTY_PHOIBLE_SEARCH_HINT,
            EMPTY_SHARED_FEATURES_HINT,
            MATCH_MODE_TOOLTIP_STRICT_ACTIVE,
            MATCH_MODE_TOOLTIP_WILDCARD_ACTIVE,
            VOWEL_CHART_ACCESSIBLE_NAME,
        )

        payload["empty_natural_class_hint"] = EMPTY_NATURAL_CLASS_HINT
        payload["empty_shared_features_hint"] = EMPTY_SHARED_FEATURES_HINT
        payload["empty_phoible_search_hint"] = EMPTY_PHOIBLE_SEARCH_HINT
        # Bundled-inventory stem the web app boots into. Single
        # source so the build-time bootstrap (below) and the
        # runtime default-pick in main.js can never drift to
        # different files.
        payload["default_inventory_stem"] = DEFAULT_INVENTORY_STEM
        # Wildcard-toggle tooltip strings. Same single-source
        # pattern: the desktop imports the constants directly; the
        # web reads them from this baked payload.
        payload["match_mode_tooltip_strict_active"] = (
            MATCH_MODE_TOOLTIP_STRICT_ACTIVE
        )
        payload["match_mode_tooltip_wildcard_active"] = (
            MATCH_MODE_TOOLTIP_WILDCARD_ACTIVE
        )
        # Accessibility strings. Same SSOT pattern: shared Python
        # constants drive both the web's aria-label attributes and
        # the desktop's setAccessibleName calls.
        payload["vowel_chart_accessible_name"] = VOWEL_CHART_ACCESSIBLE_NAME
        # Per-segment aria label template. The JS interpolates
        # ``{seg}`` so a future change to the convention (e.g.
        # square brackets) is one Python edit.
        payload["seg_accessible_label_template"] = "/{seg}/"
        # Enum value tables. JS previously hardcoded these as
        # ``Object.freeze({...})`` literals that silently drifted
        # if a Python member was renamed. Baking them via the
        # payload makes the Python enum the single source of
        # truth; the parity test at
        # ``shared/tests/test_relay_smoke.py`` confirms each
        # member is relayed (name and value).
        from phonology_shared.presentation.palette import (
            PaletteMode,
            Theme,
        )
        from phonology_shared.theory.feature_engine import MatchMode

        # Dict KEYS are the Python enum's UPPER_SNAKE_CASE member
        # names (matching the JS access pattern ``MODE.SEG_TO_FEAT``);
        # VALUES are the wire-stable string values JS holds in
        # ``state.mode`` and round-trips through the bridge.
        payload["mode_values"] = {  # type: ignore[assignment]
            m.name: m.value for m in module.Mode
        }
        payload["theme_values"] = {  # type: ignore[assignment]
            t.name: t.value for t in Theme
        }
        payload["palette_mode_values"] = {  # type: ignore[assignment]
            pm.name: pm.value for pm in PaletteMode
        }
        payload["match_mode_values"] = {  # type: ignore[assignment]
            mm.name: mm.value for mm in MatchMode
        }
        return payload
    finally:
        sys.modules.pop(module_name, None)


def _vowel_corner_lines(shape: str) -> list[str]:
    """Emit ``--vowel-<shape>-<corner>`` variables for every corner
    of the silhouette so the CSS clip-path can reference them
    directly. The back edge (top-right / bottom-right) is emitted as
    a ``calc()`` that mixes the back-anchor percentage with the
    pixel-offset captured in
    :py:attr:`VowelChartSilhouette.back_right_pixel_offset`; the
    same formula the desktop and web renderers apply at runtime, so
    the canonical bake stays aligned with the interactive renders.

    Also emits ``--vowel-<shape>-rounded-points`` for the
    "soft modern" silhouette outline: a polygon points string
    with each corner replaced by ``segments_per_corner+1`` points
    interpolated along a quadratic Bezier (see
    ``rounded_silhouette_polygon_points``). CSS rules consume
    this via ``clip-path: polygon(var(--vowel-<shape>-rounded-points))``.
    """
    from phonology_shared.chart.vowel_space_geometry import (
        rounded_silhouette_polygon_points,
        vowel_silhouette,
    )
    from phonology_shared.chart.vowels import VowelChartShape
    from phonology_shared.presentation.chart_style import (
        VOWEL_SILHOUETTE_CORNER_RADIUS_FRAC,
    )

    sil_obj = vowel_silhouette(VowelChartShape(shape))
    sil = _vowel_silhouette(shape)
    back_offset = sil["back_right_pixel_offset"]
    top_right_calc = f"calc({sil['top_right'] * 100:.3f}% + {back_offset}px)"
    bottom_right_calc = (
        f"calc({sil['bottom_right'] * 100:.3f}% + {back_offset}px)"
    )
    rounded_points = rounded_silhouette_polygon_points(
        sil_obj,
        VOWEL_SILHOUETTE_CORNER_RADIUS_FRAC,
    )
    return [
        f"  --vowel-{shape}-top-left: {sil['top_left'] * 100:.3f}%;",
        f"  --vowel-{shape}-top-right: {top_right_calc};",
        f"  --vowel-{shape}-bottom-left: {sil['bottom_left'] * 100:.3f}%;",
        f"  --vowel-{shape}-bottom-right: {bottom_right_calc};",
        f"  --vowel-{shape}-top-y: {sil['top_y'] * 100:.3f}%;",
        f"  --vowel-{shape}-bottom-y: {sil['bottom_y'] * 100:.3f}%;",
        f"  --vowel-{shape}-rounded-points: {rounded_points};",
    ]


def _vowel_silhouette(shape: str) -> dict[str, float | int]:
    """Canonical silhouette field values for the given shape. Reads
    :py:func:`vowel_space_geometry.vowel_silhouette` so the bake's numbers
    match what ``build_vowel_chart_geometry`` produces for an
    inventory-free chart."""
    from phonology_shared.chart.vowel_space_geometry import vowel_silhouette
    from phonology_shared.chart.vowels import VowelChartShape

    sil = vowel_silhouette(VowelChartShape(shape))
    return {
        "top_left": sil.top_left,
        "top_right": sil.top_right,
        "bottom_left": sil.bottom_left,
        "bottom_right": sil.bottom_right,
        "top_y": sil.top_y,
        "bottom_y": sil.bottom_y,
        "back_right_pixel_offset": sil.back_right_pixel_offset,
    }


def generate_layout_css() -> None:
    """Emit ``layout.css`` from the constants in
    ``phonology_shared.presentation.layout`` so the same numbers drive both
    the desktop's Qt splitter / chart sizing and the web's CSS grid.
    Edits to the shared constants propagate to both on the next build.
    Mirrors the ``generate_theme_css`` pattern.
    """
    print("Generating layout.css from layout.py...")
    mod = _load_layout_module()
    # Vowel-cell density tiers live in the chart layer (they feed
    # the geometry's natural-height request); imported here so the
    # rendered CSS heights come from the same source.
    from phonology_shared.chart.vowel_space_geometry import (
        DENSITY_TIER_DENSE_BTN_H,
        DENSITY_TIER_ULTRA_BTN_H,
    )
    from phonology_shared.presentation.chart_style import (
        VOWEL_H_DENSITY_TIER_DENSE_BTN_W,
        VOWEL_H_DENSITY_TIER_ULTRA_BTN_W,
    )

    lines: list[str] = [
        "/* SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0",
        " * Required Notice: Copyright 2026 John Winstead,",
        " * https://github.com/jhnwnstd/phono-feature */",
        "/* AUTO-GENERATED from shared/src/phonology_shared/presentation/layout.py",
        " * by web/scripts/build.py. Do not edit by hand. */",
        ":root {",
        # Pane-width thresholds.
        f"  --seg-min-w: {mod.SEG_MIN_W}px;",
        f"  --feat-min-w: {mod.FEAT_MIN_W}px;",
        # Cushion added to feat pane width by
        # ``layout.distribute_pane_widths`` (desktop) so the cards
        # don't sit flush against the splitter handle. Web grid
        # adds the same cushion via
        # ``calc(max-content + var(--feat-cushion))`` so both
        # surfaces reserve the same right-edge breathing room.
        f"  --feat-cushion: {mod.FEAT_CUSHION_PX}px;",
        f"  --min-feat-card-w: {mod.MIN_FEAT_CARD_W}px;",
        f"  --vowel-stack-w: {mod.VOWEL_STACK_W}px;",
        (
            f"  --vowel-pair-gap: calc({mod.VOWEL_PAIR_GAP_PX}"
            f" * var(--unit, 1px));"
        ),
        (
            f"  --vowel-pair-separator: calc({mod.VOWEL_PAIR_SEPARATOR_PX}"
            f" * var(--unit, 1px));"
        ),
        # Silhouette corners for both shapes, in the data area's
        # normalised ``[0, 1]`` coordinate space. Derived in
        # ``vowel_space_geometry.vowel_silhouette`` so the silhouette
        # outline exactly hugs the back-anchored cell positions:
        # the right edge is vertical at the back-pair's outer edge
        # and the left edge slants from front-close-left to
        # front-open-left.
        *_vowel_corner_lines("trapezoid"),
        *_vowel_corner_lines("triangle"),
        f"  --collapse-w: {mod.COLLAPSE_W}px;",
        # Content-density tokens are wrapped in ``calc(N * var(--unit,
        # 1px))`` so the whole ladder scales together with the fluid
        # ``--unit`` token style.css sets from viewport size. ``--unit``
        # is capped at ``1px`` so at or above the design floor
        # (MIN_FIRST_LAUNCH_W x MIN_FIRST_LAUNCH_H) these resolve to the
        # exact literals the desktop uses; below the floor they shrink
        # proportionally, floored at 0.75px, so the browser view no
        # longer runs out of room on small laptops / Chromebooks.
        # Pane min-widths, breakpoints, region constraints, radii,
        # borders, alphas, and heading/icon fonts stay raw pixels.
        f"  --seg-btn-w: calc({mod.BTN_W} * var(--unit, 1px));",
        f"  --seg-btn-gap: calc({mod.BTN_GAP} * var(--unit, 1px));",
        f"  --editor-cell-size: calc({mod.EDITOR_CELL_PX} * var(--unit, 1px));",
        f"  --seg-btn-h: calc({mod.SEG_BTN_H} * var(--unit, 1px));",
        f"  --seg-btn-row-h: calc({mod.SEG_BTN_ROW_H} * var(--unit, 1px));",
        (
            f"  --seg-group-header-h: calc({mod.SEG_GROUP_HEADER_H}"
            f" * var(--unit, 1px));"
        ),
        (
            f"  --vowel-cell-dense-h: calc({DENSITY_TIER_DENSE_BTN_H}"
            f" * var(--unit, 1px));"
        ),
        (
            f"  --vowel-cell-ultra-h: calc({DENSITY_TIER_ULTRA_BTN_H}"
            f" * var(--unit, 1px));"
        ),
        # Horizontal density tiers for wide capsule pills: mirror
        # the vertical tier's role but on the width axis so !Xoo /
        # !Xu qualities with 5-6 phonation variants render with the
        # narrower buttons the shrink solver already reserved.
        # Same ``--unit`` multiplication so the horizontal tier
        # obeys the viewport scaling ladder the whole vowel space
        # scales through.
        (
            f"  --vowel-cell-dense-w: calc({VOWEL_H_DENSITY_TIER_DENSE_BTN_W}"
            f" * var(--unit, 1px));"
        ),
        (
            f"  --vowel-cell-ultra-w: calc({VOWEL_H_DENSITY_TIER_ULTRA_BTN_W}"
            f" * var(--unit, 1px));"
        ),
        f"  --feat-row-h: calc({mod.FEAT_ROW_H} * var(--unit, 1px));",
        (
            f"  --feat-card-chrome-h: calc({mod.FEAT_CARD_CHROME_H}"
            f" * var(--unit, 1px));"
        ),
        f"  --feat-btn-w: calc({mod.FEAT_BTN_W} * var(--unit, 1px));",
        f"  --feat-btn-h: calc({mod.FEAT_BTN_H} * var(--unit, 1px));",
        f"  --feat-badge-w: calc({mod.FEAT_BADGE_W} * var(--unit, 1px));",
        f"  --space-xs: calc({mod.SPACING_PX['xs']} * var(--unit, 1px));",
        f"  --space-sm: calc({mod.SPACING_PX['sm']} * var(--unit, 1px));",
        f"  --space-md: calc({mod.SPACING_PX['md']} * var(--unit, 1px));",
        f"  --space-lg: calc({mod.SPACING_PX['lg']} * var(--unit, 1px));",
        f"  --space-xl: calc({mod.SPACING_PX['xl']} * var(--unit, 1px));",
        f"  --radius-sm: {mod.RADIUS_PX['sm']}px;",
        f"  --radius-md: {mod.RADIUS_PX['md']}px;",
        f"  --radius-lg: {mod.RADIUS_PX['lg']}px;",
        f"  --seg-btn-radius: {mod.SEG_BTN_RADIUS_PX}px;",
        f"  --control-h-md: calc({mod.TOOLBAR_BTN_H} * var(--unit, 1px));",
        f"  --control-h-xs: calc({mod.PANEL_CLEAR_BTN_H} * var(--unit, 1px));",
        f"  --panel-chrome-v: calc({mod.PANEL_CHROME_V} * var(--unit, 1px));",
        f"  --min-top-pane-h: calc({mod.MIN_TOP_PANE_H} * var(--unit, 1px));",
        f"  --min-analysis-h: calc({mod.MIN_ANALYSIS_H} * var(--unit, 1px));",
        f"  --content-max-w: {mod.CONTENT_MAX_W_ABS}px;",
    ]
    # Web font-size ladder, relayed from ``constants.py``. Web CSS
    # rules read these so a future ladder revision is one Python
    # constant edit, not a sweep of every ``font-size:`` declaration.
    constants_mod = _load_constants_module()
    lines.extend(
        [
            "  /* Font-size ladder (from constants.py). Body-copy tiers",
            "     scale with ``--unit`` but never below ``--font-size-min-px``",
            "     so text stays legible at any viewport size.",
            "     ``--font-size-icon`` and ``--font-size-heading`` stay fixed",
            "     to preserve heading hierarchy. */",
            f"  --font-size-icon: {constants_mod.FONT_SIZE_ICON_PX}px;",
            f"  --font-size-heading: {constants_mod.FONT_SIZE_HEADING_PX}px;",
            (
                f"  --font-size-base: max(var(--font-size-min-px),"
                f" calc({constants_mod.FONT_SIZE_BASE_PX}"
                f" * var(--unit, 1px)));"
            ),
            (
                f"  --font-size-control: max(var(--font-size-min-px),"
                f" calc({constants_mod.FONT_SIZE_CONTROL_PX}"
                f" * var(--unit, 1px)));"
            ),
            (
                f"  --font-size-meta: max(var(--font-size-min-px),"
                f" calc({constants_mod.FONT_SIZE_META_PX}"
                f" * var(--unit, 1px)));"
            ),
            (
                f"  --font-size-label: max(var(--font-size-min-px),"
                f" calc({constants_mod.FONT_SIZE_LABEL_PX}"
                f" * var(--unit, 1px)));"
            ),
            (
                f"  --font-size-micro: max(var(--font-size-min-px),"
                f" calc({constants_mod.FONT_SIZE_MICRO_PX}"
                f" * var(--unit, 1px)));"
            ),
            # ``rasterizeText`` reads this floor so the JS-side font-shrink
            # loop's lower bound stays in lockstep with the Python one.
            f"  --font-size-min-px: {constants_mod.FONT_SIZE_MIN_PX}px;",
        ]
    )
    # Vowel-chart visual policy: title font / padding / letter-spacing,
    # axis labels, contrast-set spacing, silhouette stroke + alpha.
    # Single source of truth at
    # ``shared/.../presentation/chart_style.py``; desktop reads via
    # import, web reads via these CSS vars. Pre-relay these values
    # quietly drifted (desktop title 8pt-Bold vs web 11px/600).
    chart_style = _load_chart_style_module()
    title_pad = chart_style.VOWEL_CHART_TITLE_PADDING_PX
    lines.extend(
        [
            "  /* Vowel-chart visual policy (from chart_style.py). Row",
            "     heights, gaps, and label fonts scale with ``--unit``",
            "     so the chart shrinks alongside the rest of the content",
            "     ladder. Fonts are floored at ``--font-size-min-px``.",
            "     Weights, letter-spacings, radii, alphas, and outline",
            "     geometry constants stay raw. */",
            (
                "  --vowel-chart-title-font: max(var(--font-size-min-px),"
                f" calc({chart_style.VOWEL_CHART_TITLE_FONT_PX}"
                f" * var(--unit, 1px)));"
            ),
            (
                "  --vowel-chart-title-weight: "
                f"{chart_style.VOWEL_CHART_TITLE_FONT_WEIGHT};"
            ),
            (
                "  --vowel-chart-title-letter-spacing: "
                f"{chart_style.VOWEL_CHART_TITLE_LETTER_SPACING_PX}px;"
            ),
            (
                "  --vowel-chart-title-padding: "
                + " ".join(f"calc({v} * var(--unit, 1px))" for v in title_pad)
                + ";"
            ),
            (
                "  --vowel-chart-title-h: "
                f"calc({chart_style.VOWEL_CHART_TITLE_H_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-chart-col-header-h: "
                f"calc({chart_style.VOWEL_CHART_COL_HEADER_H_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-chart-col-label-gap-bottom: "
                f"calc({chart_style.VOWEL_CHART_COL_LABEL_GAP_BOTTOM_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-chart-pad-r: "
                f"calc({chart_style.VOWEL_CHART_PAD_R_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-chart-pad-b: "
                f"calc({chart_style.VOWEL_CHART_PAD_B_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-chart-row-label-gap: "
                f"calc({chart_style.VOWEL_CHART_ROW_LABEL_GAP_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-pair-shift: "
                f"calc({chart_style.VOWEL_PAIR_SHIFT_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-cell-stack-gap: "
                f"calc({chart_style.VOWEL_CELL_STACK_GAP_PX}"
                f" * var(--unit, 1px));"
            ),
            # Pair-capsule frame radius (one step rounder than the shared
            # ``--seg-btn-radius`` cells it holds) and the faint capsule
            # divider alpha, so both renderers read one source.
            (
                "  --vowel-capsule-radius: "
                f"{chart_style.VOWEL_CAPSULE_RADIUS_PX}px;"
            ),
            (
                "  --vowel-capsule-divider-alpha: "
                f"{chart_style.VOWEL_CAPSULE_DIVIDER_ALPHA};"
            ),
            # Draw-only outset of the trapezoid outline (chips float
            # inside it); the outline pseudo-elements extend by this and
            # refreshPolygon remaps the outset polygon into that box.
            (
                "  --vowel-silhouette-inset: "
                f"calc({chart_style.VOWEL_SILHOUETTE_INSET_PX}"
                f" * var(--unit, 1px));"
            ),
            # Flat interior wash (border colour at this % over the pane)
            # so the vowel field reads as a distinct map surface.
            (
                "  --vowel-field-tint: "
                f"{chart_style.VOWEL_FIELD_TINT_ALPHA * 100:g}%;"
            ),
            (
                "  --seg-group-header-font: max(var(--font-size-min-px),"
                f" calc({chart_style.SEG_GROUP_HEADER_FONT_PX}"
                f" * var(--unit, 1px)));"
            ),
            (
                "  --seg-group-header-weight: "
                f"{chart_style.SEG_GROUP_HEADER_FONT_WEIGHT};"
            ),
            (
                "  --seg-group-header-letter-spacing: "
                f"{chart_style.SEG_GROUP_HEADER_LETTER_SPACING_PX}px;"
            ),
            (
                "  --seg-group-header-padding: "
                + " ".join(
                    f"calc({v} * var(--unit, 1px))"
                    for v in chart_style.SEG_GROUP_HEADER_PADDING_PX
                )
                + ";"
            ),
            (
                "  --seg-group-gap: "
                f"calc({chart_style.SEG_GROUP_GAP_PX} * var(--unit, 1px));"
            ),
            (
                "  --feat-row-padding-v: "
                f"calc({chart_style.FEAT_ROW_PADDING_V_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --feat-row-padding-h: "
                f"calc({chart_style.FEAT_ROW_PADDING_H_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --feat-row-gap: "
                f"calc({chart_style.FEAT_ROW_GAP_PX} * var(--unit, 1px));"
            ),
            ("  --feat-btn-radius: " f"{chart_style.FEAT_BTN_RADIUS_PX}px;"),
            (
                "  --feat-row-h-compact: "
                f"calc({chart_style.FEAT_ROW_H_COMPACT_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --feat-row-padding-v-compact: "
                f"calc({chart_style.FEAT_ROW_PADDING_V_COMPACT_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --feat-btn-w-compact: "
                f"calc({mod.FEAT_BTN_W_COMPACT} * var(--unit, 1px));"
            ),
            (
                "  --feat-btn-h-compact: "
                f"calc({mod.FEAT_BTN_H_COMPACT} * var(--unit, 1px));"
            ),
            (
                "  --feat-badge-w-compact: "
                f"calc({mod.FEAT_BADGE_W_COMPACT} * var(--unit, 1px));"
            ),
            ("  --border-thin: " f"{chart_style.BORDER_PX['thin']}px;"),
            ("  --border-std: " f"{chart_style.BORDER_PX['std']}px;"),
            ("  --border-thick: " f"{chart_style.BORDER_PX['thick']}px;"),
            (
                "  --vowel-chart-col-label-font: max(var(--font-size-min-px),"
                f" calc({chart_style.VOWEL_CHART_COL_LABEL_FONT_PX}"
                f" * var(--unit, 1px)));"
            ),
            (
                "  --vowel-chart-col-label-letter-spacing: "
                f"{chart_style.VOWEL_CHART_COL_LABEL_LETTER_SPACING_PX}px;"
            ),
            (
                "  --vowel-chart-row-label-font: max(var(--font-size-min-px),"
                f" calc({chart_style.VOWEL_CHART_ROW_LABEL_FONT_PX}"
                f" * var(--unit, 1px)));"
            ),
            (
                "  --vowel-chart-row-label-weight: "
                f"{chart_style.VOWEL_CHART_ROW_LABEL_FONT_WEIGHT};"
            ),
            (
                "  --vowel-chart-row-label-gutter: "
                f"calc({chart_style.VOWEL_CHART_ROW_LABEL_GUTTER_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-chart-contrast-set-row-gap: "
                f"calc({chart_style.VOWEL_CHART_CONTRAST_SET_ROW_GAP_PX}"
                f" * var(--unit, 1px));"
            ),
            (
                "  --vowel-silhouette-stroke: "
                f"{chart_style.VOWEL_SILHOUETTE_STROKE_PX}px;"
            ),
            (
                "  --vowel-silhouette-corner-radius-frac: "
                f"{chart_style.VOWEL_SILHOUETTE_CORNER_RADIUS_FRAC};"
            ),
            (
                "  --vowel-silhouette-alpha: "
                f"{chart_style.VOWEL_SILHOUETTE_ALPHA};"
            ),
            ("  --vowel-guide-alpha: " f"{chart_style.VOWEL_GUIDE_ALPHA};"),
            (
                "  --vowel-guide-stroke-px: "
                f"{chart_style.VOWEL_GUIDE_STROKE_PX}px;"
            ),
            (
                "  --vowel-chart-data-min-h: "
                f"{chart_style.VOWEL_CHART_DATA_MIN_H_PX}px;"
            ),
            (
                # Shared canonical floor for the rendered chart
                # width. JS reads this and adds its own
                # ``WEB_VOWEL_CHART_W_ADJ``; see the parallel
                # ``MIN_VOWEL_CHART_W_PX`` consumer in
                # desktop/.../vowel_chart.py.
                "  --min-vowel-chart-w: "
                f"{mod.MIN_VOWEL_CHART_W_PX}px;"
            ),
        ]
    )
    # Per-region size contract emitted as ``--<key>-min-w/max-w/
    # min-h/max-h`` plus ``--<key>-overflow`` for the documented
    # strategy. Web style.css rules consume these via ``var(--seg-btn-
    # min-w)`` etc. so the relay is symmetric with the Qt-side
    # ``setMinimumSize`` calls in Phase C.
    lines.append("  /* Region constraints (from layout.py). */")
    for key, region in mod.REGION_CONSTRAINTS.items():
        css_key = _css_var_name(key)
        lines.append(f"  --{css_key}-min-w: {region.min_w}px;")
        if region.max_w is not None:
            lines.append(f"  --{css_key}-max-w: {region.max_w}px;")
        lines.append(f"  --{css_key}-min-h: {region.min_h}px;")
        if region.max_h is not None:
            lines.append(f"  --{css_key}-max-h: {region.max_h}px;")
        lines.append(f"  --{css_key}-overflow: {region.overflow};")
    lines.extend(["}", ""])
    # Register ``--vowel-silhouette-inset`` as ``<length>`` so
    # ``getComputedStyle().getPropertyValue("--vowel-silhouette-inset")``
    # in ``web/js/vowel_chart.js`` resolves ``calc(... * var(--unit))``
    # to px instead of returning the raw ``calc(...)`` string (which
    # ``parseFloat`` would turn into ``NaN`` -> ``0``).
    lines.extend(
        [
            "@property --vowel-silhouette-inset {",
            '  syntax: "<length>";',
            "  inherits: true;",
            f"  initial-value: {chart_style.VOWEL_SILHOUETTE_INSET_PX}px;",
            "}",
            "",
        ]
    )
    # Container-query thresholds derived from the same Python
    # constants. The seg-pane uses ``VOWEL_STACK_W`` to decide
    # whether the vowel chart floats beside the consonant grid or
    # drops below it; baking the rule here means changing
    # ``VOWEL_STACK_W`` in Python automatically rewrites the CSS
    # threshold on the next build (no hand-edits to ``style.css``).
    # Container-query thresholds derived from layout.py. Both branches
    # of the seg-pane host layout live in the same generated file so
    # they share a single Python constant (``VOWEL_STACK_W``); putting
    # the ``float: right`` branch in ``style.css`` instead let the
    # ordinary cascade beat the container query's ``float: none`` and
    # kept the chart pinned to the right at every width (bug: at
    # ~640 px the consonants got squished into the tiny slot beside the
    # chart instead of dropping below it).
    stack_w = mod.VOWEL_STACK_W
    lines.extend(
        [
            "/* Container-query thresholds derived from layout.py. */",
            f"@container (min-width: {stack_w}px) {{",
            "  .seg-vowels { float: right; }",
            "}",
            f"@container (max-width: {stack_w - 1}px) {{",
            "  .seg-vowels {",
            "    float: none;",
            "    margin: var(--space-md) 0 0 0;",
            "    max-width: 100%;",
            "    min-width: 0;",
            "  }",
            # In stacked mode the chart is a full-width block above
            # the consonants, so consonant rows have the whole pane
            # to lay out across. The JS relayout pass also detects
            # this via getComputedStyle().cssFloat, but the CSS wins
            # for the brief pre-relayout frame and any transient JS
            # miss (e.g. observer not yet attached).
            "  #seg-grid .seg-row { display: flex !important; }",
            "}",
            "",
        ]
    )
    (DIST / "layout.css").write_text("\n".join(lines))
    print(f"  {len(lines) - 4} layout tokens")


def _strip_python_for_bundle(src: str, filename: str) -> str:
    """Strip non-SPDX comments and docstrings from bundled ``.py`` files
    using ``ast`` so Pyodide downloads and parses far less source text on
    cold boot. Preserves SPDX license headers and ``Required Notice``
    lines verbatim."""
    spdx = [
        ln
        for ln in src.splitlines()
        if "SPDX-License-Identifier" in ln or "Required Notice:" in ln
    ]
    tree = ast.parse(src, filename=filename)
    for node in ast.walk(tree):
        if isinstance(
            node,
            (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
        ):
            if (
                node.body
                and isinstance(node.body[0], ast.Expr)
                and isinstance(node.body[0].value, ast.Constant)
                and isinstance(node.body[0].value.value, str)
            ):
                if len(node.body) == 1:
                    node.body[0] = ast.Pass()
                else:
                    node.body.pop(0)
    header = ("\n".join(spdx) + "\n") if spdx else ""
    out = header + ast.unparse(tree) + "\n"
    compile(out, filename, "exec")
    return out


def write_python_bundle() -> None:
    """Pack the shared package + api.py into ``python_bundle.zip``
    and mount via zipimport at runtime.

    One binary fetch + one ``writeFile`` instead of fetch +
    JSON.parse + N writeFiles. Compressed on the wire via
    ZIP_DEFLATED even without server gzip. The loose ``dist/shared``
    tree is removed after bundling so only the zip ships.

    Zip layout (single namespace, one sys.path entry suffices)::

        phonology_shared/__init__.py
        phonology_shared/data/__init__.py
        phonology_shared/data/inventory.py
        phonology_shared/theory/feature_engine.py
        phonology_shared/chart/consonants.py
        phonology_shared/chart/vowels.py
        phonology_shared/presentation/palette.py
        ...
        phonology_shared/editor/grid.py
        phonology_shared/editor/setup.py
        api.py
    """
    print("Bundling Python sources into zip...")
    out = DIST / "python_bundle.zip"
    shared_root = DIST / "shared"
    entries: list[tuple[str, Path]] = []
    for path in sorted(shared_root.rglob("*.py")):
        entries.append((path.relative_to(shared_root).as_posix(), path))
    # Non-Python data files that ship inside the package and load via
    # importlib.resources at runtime (PanPhon lookup snapshot). The
    # PHOIBLE *data* (~5 MB) and *index* (~1 MB) files are intentionally
    # excluded: both ship as separate static assets under ``dist/`` so
    # the cold Pyodide boot path stays cheap and the precached bundle
    # stays small. The dialog fetches and injects them on first PHOIBLE
    # click via the bridge (phoible_load_index / phoible_load_data).
    lazy_generated = {
        "_phoible_data.generated.json",
        "_phoible_index.generated.json",
    }
    for path in sorted(shared_root.rglob("*.generated.json")):
        if path.name in lazy_generated:
            continue
        entries.append((path.relative_to(shared_root).as_posix(), path))
    entries.append(("api.py", DIST / "api.py"))
    # The zip is itself a redistributable copy of the shared sources,
    # so the license terms and the Required Notice travel inside it,
    # next to the mirrored package they cover.
    entries.append(("LICENSE", REPO_ROOT / "LICENSE"))
    entries.append(("NOTICE", REPO_ROOT / "NOTICE"))

    with zipfile.ZipFile(
        out,
        "w",
        compression=zipfile.ZIP_DEFLATED,
        compresslevel=9,
    ) as zf:
        # Write each member through an explicit ZipInfo with a fixed
        # timestamp instead of zf.write(), which embeds the file's real
        # st_mtime into the local-file header. Without this, the zip
        # bytes (and therefore the content hash and the service-worker
        # build_id) change on every build even when the source is
        # byte-identical, forcing returning visitors to re-download the
        # bundle and bumping the SW cache on every deploy.
        for zip_path, src in entries:
            zinfo = zipfile.ZipInfo(zip_path, date_time=(1980, 1, 1, 0, 0, 0))
            zinfo.compress_type = zipfile.ZIP_DEFLATED
            zinfo.external_attr = 0o644 << 16
            payload = src.read_bytes()
            if zip_path.endswith(".py"):
                payload = _strip_python_for_bundle(
                    payload.decode("utf-8"), zip_path
                ).encode("utf-8")
            zf.writestr(zinfo, payload, compresslevel=9)

    shutil.rmtree(shared_root, ignore_errors=True)
    raw = sum(p.stat().st_size for _, p in entries if p.exists())
    print(
        f"  {len(entries)} files, {out.stat().st_size} bytes zip ({raw} raw)"
    )


def copy_phoible_data_asset() -> None:
    """Copy the PHOIBLE data JSON + the attribution file to dist/.

    The data JSON is lazy-loaded by main.js on first PHOIBLE click,
    not included in the Pyodide bundle, so it ships as a plain
    static asset alongside the inventories. The :py:func:`hash_assets`
    step below applies the same content-hash + asset-manifest
    treatment it does for every other static file so the browser
    cache key updates whenever PHOIBLE is re-baked.

    PHOIBLE_LICENSE.txt is the GPL-3.0 + CC BY-SA 3.0 attribution
    document the user can link from the dialog's citation chip;
    ships unhashed at a stable URL so the link in the HTML doesn't
    rot per build.
    """
    src = SHARED_PKG / "editor" / "_phoible_data.generated.json"
    if not src.exists():
        # No bake produced (cache missing); the PHOIBLE provider is
        # already excluded from the registry so the dialog won't
        # try to fetch this asset.
        return
    dst = DIST / "phoible_data.json"
    shutil.copy(src, dst)
    kb = dst.stat().st_size / 1024
    print(f"Copying PHOIBLE data asset...\n  {kb:.0f} KB -> {dst.name}")

    license_src = WEB_DIR / "scripts" / "phoible_cache" / "PHOIBLE_LICENSE.txt"
    if license_src.exists():
        shutil.copy(license_src, DIST / "PHOIBLE_LICENSE.txt")
        print("  PHOIBLE_LICENSE.txt -> dist/")


def copy_phoible_index_asset() -> None:
    """Copy the PHOIBLE index JSON to dist/ as a lazy static asset.

    The index (language list + inventory descriptors, ~1 MB raw) is
    externalized from ``python_bundle.zip`` the same way the data file
    is, so it is not precached on a cold boot for the majority who never
    open the PHOIBLE picker. main.js fetches it on first picker open and
    injects it via the ``phoible_load_index`` bridge. :py:func:`hash_assets`
    content-hashes it like the data asset.
    """
    src = SHARED_PKG / "editor" / "_phoible_index.generated.json"
    if not src.exists():
        # No bake produced (cache missing); the asset manifest will lack
        # ``phoible_index`` and main.js hides the PHOIBLE entry.
        return
    dst = DIST / "phoible_index.json"
    shutil.copy(src, dst)
    kb = dst.stat().st_size / 1024
    print(f"Copying PHOIBLE index asset...\n  {kb:.0f} KB -> {dst.name}")


def copy_ipa_font_asset() -> None:
    """Copy the subset Charis SIL Regular woff2 + its OFL license.

    The font lives at ``web/assets/charis-ipa.woff2`` (committed,
    refreshed by running ``web/scripts/subset_ipa_font.py`` against
    the source TTF). Shipping a vendored subset means the build
    pipeline does not need fonttools at deploy time and the
    ``@font-face`` URL in ``style.css`` resolves against a known
    asset.

    The license file ships at a stable URL so the citation link in
    ``style.css`` (and the about section) does not rot per build.
    """
    font_src = WEB_DIR / "assets" / "charis-ipa.woff2"
    if not font_src.exists():
        print(
            "  WARNING: Charis IPA woff2 not found at "
            f"{font_src}; run web/scripts/subset_ipa_font.py first."
        )
        return
    dst = DIST / "charis-ipa.woff2"
    shutil.copy(font_src, dst)
    kb = dst.stat().st_size / 1024
    print(f"Copying IPA font asset...\n  {kb:.0f} KB -> {dst.name}")

    license_src = WEB_DIR / "assets" / "CHARIS_SIL_LICENSE.txt"
    if license_src.exists():
        shutil.copy(license_src, DIST / "CHARIS_SIL_LICENSE.txt")
        print("  CHARIS_SIL_LICENSE.txt -> dist/")


def write_bootstrap() -> None:
    """Precompute the default inventory's render summary so the web
    app can paint its initial UI before Pyodide finishes loading.

    Runs in a subprocess to isolate the import side effects. Best-
    effort: a failed precompute logs a warning and the build
    continues; main.js falls back to the bridge-driven render path.
    """
    print("Precomputing default inventory bootstrap...")
    # Single source of truth for the default-inventory stem;
    # main.js reads the same value via the inlined status-text
    # payload (see ``_build_status_text_payload``).
    from phonology_shared.presentation.constants import (
        DEFAULT_INVENTORY_STEM,
    )

    default_inv = INVENTORIES / f"{DEFAULT_INVENTORY_STEM}.json"
    if not default_inv.exists():
        print(f"  skipped: no default inventory at {default_inv}")
        return
    label = _inventory_label(default_inv)
    code = (
        "import sys, json\n"
        f"sys.path.insert(0, {str(SHARED_SRC)!r})\n"
        f"sys.path.insert(0, {str(WEB_DIR / 'src')!r})\n"
        "from phonology_web import api\n"
        f"text = open({str(default_inv)!r}, encoding='utf-8-sig').read()\n"
        f"summary = api.load_inventory_json(text, {label!r})\n"
        # Empty-selection analysis tabs ("Click a segment...") so the
        # bootstrap render paints the no-selection hints with the first
        # frame instead of after Pyodide boots; the bridge-ready pass
        # returns the identical payload, so setAnalysisTabs's identity
        # skip makes that repaint a no-op.
        "summary['analysis_tabs'] = "
        "api.analyze_segments([])['analysis_tabs']\n"
        "sys.stdout.write(json.dumps(summary, ensure_ascii=False))\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        print(
            "  WARNING: bootstrap precompute failed; "
            "main.js will fall back to bridge-driven render",
        )
        print(f"  stderr: {result.stderr.strip()[:500]}")
        return
    out = DIST / "bootstrap.json"
    out.write_text(result.stdout, encoding="utf-8")
    print(f"  bootstrap.json: {out.stat().st_size} bytes")


def _json_for_script(obj: Any, **kwargs: Any) -> str:
    """Serialize ``obj`` for embedding inside a ``<script>`` element.

    Escapes ``<`` as ``\\u003c`` so embedded strings containing
    ``</script>`` or ``<!--`` cannot terminate the script block.
    """
    return json.dumps(obj, **kwargs).replace("<", "\\u003c")


def _hashed_name(path: Path, hash_len: int = 10) -> str:
    """``name.ext`` -> ``name.<hex>.ext``."""
    h = hashlib.sha256(path.read_bytes()).hexdigest()[:hash_len]
    return f"{path.stem}.{h}{path.suffix}"


def hash_assets() -> None:
    """Rename build outputs to content-hashed filenames and rewrite
    references so any change gets a fresh URL.

    GitHub Pages caches assets at ``max-age=600`` with no header
    override, so cache-busting has to live in the URL itself. The
    only unhashed file is ``index.html`` (the browser fetches it
    by URL); it carries hashed references to everything else plus
    an inline ``application/json`` block (``id="asset-manifest"``)
    that maps logical names to hashed URLs for main.js to read.

    Order: hash files before the files that reference them
    (inventories before the inventory manifest, etc.).
    """
    print("Hashing assets for cache-busting...")
    runtime_map: dict[str, str] = {}
    full_map: dict[str, str] = {}

    # 1. Individual inventory JSON files. Rewrite the manifest's
    #    ``file`` field to the hashed names before hashing it.
    inv_manifest_path = DIST / "inventories.json"
    inv_manifest = json.loads(inv_manifest_path.read_text(encoding="utf-8"))
    for entry in inv_manifest:
        old = DIST / entry["file"]
        new_name = _hashed_name(old)
        old.rename(old.with_name(new_name))
        entry["file"] = f"inventories/{new_name}"
        full_map[Path(old).name] = new_name

    # 2. The inventory manifest.
    inv_manifest_path.write_text(
        json.dumps(inv_manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    new_inv_manifest = _hashed_name(inv_manifest_path)
    inv_manifest_path.rename(DIST / new_inv_manifest)
    runtime_map["inventories_manifest"] = new_inv_manifest
    full_map["inventories.json"] = new_inv_manifest

    # 3. python_bundle.zip (the loose api.py is inside it already).
    (DIST / "api.py").unlink(missing_ok=True)
    py_bundle = DIST / "python_bundle.zip"
    new_py_bundle = _hashed_name(py_bundle)
    py_bundle.rename(DIST / new_py_bundle)
    runtime_map["python_bundle"] = new_py_bundle
    full_map["python_bundle.zip"] = new_py_bundle

    # 3a. PHOIBLE data asset. Lazy-loaded by main.js on first
    #     PHOIBLE click; the hashed name lands in ``runtime_map``
    #     so ``main.js`` can ``fetch(asset_map.phoible_data)``
    #     without hard-coding the cache-busting suffix.
    phoible_data = DIST / "phoible_data.json"
    if phoible_data.exists():
        new_phoible = _hashed_name(phoible_data)
        phoible_data.rename(DIST / new_phoible)
        runtime_map["phoible_data"] = new_phoible
        full_map["phoible_data.json"] = new_phoible

    # 3a-bis. PHOIBLE index asset. Same lazy treatment as the data
    #     asset above; the hashed name lands in ``runtime_map`` so
    #     main.js can ``fetch(asset_map.phoible_index)`` and gate the
    #     PHOIBLE picker entry on the asset's presence.
    phoible_index = DIST / "phoible_index.json"
    if phoible_index.exists():
        new_phoible_index = _hashed_name(phoible_index)
        phoible_index.rename(DIST / new_phoible_index)
        runtime_map["phoible_index"] = new_phoible_index
        full_map["phoible_index.json"] = new_phoible_index

    # 3b. IPA font. Hashed BEFORE the CSS step so we can rewrite
    #     style.css's ``url("charis-ipa.woff2")`` reference to the
    #     hashed name before the CSS itself gets hashed.
    ipa_font = DIST / "charis-ipa.woff2"
    new_font_name: str | None = None
    if ipa_font.exists():
        new_font_name = _hashed_name(ipa_font)
        ipa_font.rename(DIST / new_font_name)
        full_map["charis-ipa.woff2"] = new_font_name

    # 4. CSS files referenced from index.html. style.css gets a
    #    one-time rewrite to replace the font URL with its hashed
    #    name; without this the browser fetches a stale or missing
    #    asset on the cold path.
    if new_font_name:
        style_path = DIST / "style.css"
        style_text = style_path.read_text(encoding="utf-8")
        style_text = style_text.replace(
            'url("charis-ipa.woff2")',
            f'url("{new_font_name}")',
        )
        style_path.write_text(style_text, encoding="utf-8")
    for css in ("theme.css", "layout.css", "style.css"):
        path = DIST / css
        new_name = _hashed_name(path)
        path.rename(DIST / new_name)
        full_map[css] = new_name

    # 5. The ``js/`` module directory, versioned as a UNIT rather
    #    than file by file. Per-module content hashing is not
    #    expressible here: the graph carries one deliberate mutual
    #    pair (``segments`` and ``analysis``), so hashing either would
    #    need the other's hash first. Versioning the directory
    #    sidesteps that and leaves every relative specifier inside the
    #    modules untouched; only the entry's ``./js/`` prefix is
    #    rewritten. Cache granularity is what the single-file main.js
    #    already gave: any JS change busts all of it.
    js_dir = DIST / "js"
    #    Hash RECURSIVELY and over the path RELATIVE to js/, because
    #    ``copy_static_assets`` copies the tree wholesale and the
    #    service worker precaches it the same way. A non-recursive
    #    hash over bare filenames would ship a module in a
    #    subdirectory unversioned, and would collide two same-named
    #    files in different subdirectories.
    js_files = sorted(path for path in js_dir.rglob("*") if path.is_file())
    js_hash = hashlib.sha256(
        b"".join(
            path.relative_to(js_dir).as_posix().encode() + path.read_bytes()
            for path in js_files
        )
    ).hexdigest()[:10]
    new_js_dir = f"js.{js_hash}"
    js_dir.rename(DIST / new_js_dir)
    main_path = DIST / "main.js"
    main_text = main_path.read_text(encoding="utf-8")
    # Either quote style, because a single-quoted specifier is still a
    # specifier and a rewrite that only knew about double quotes left it
    # pointing at a ./js/ directory that no longer exists in dist. An ES
    # module graph is all-or-nothing: one 404 subresource aborts the
    # whole graph, so the page boots to a blank screen with no error.
    rewritten, n_specifiers = re.subn(
        r"(['\"])\./js/", rf"\1./{new_js_dir}/", main_text
    )
    if not n_specifiers:
        raise RuntimeError(
            "main.js imports nothing from ./js/; the module graph's "
            "entry point is expected to carry the import specifiers "
            "this step rewrites"
        )
    # Post-condition, not just a count. The count above only proves the
    # rewrite fired at all; this proves it fired EVERYWHERE, which is
    # the property that actually matters and the one a quoting or
    # formatting change would silently break.
    if "./js/" in rewritten:
        leftovers = [
            line.strip() for line in rewritten.splitlines() if "./js/" in line
        ]
        raise RuntimeError(
            f"main.js still references ./js/ after the rewrite, so the "
            f"shipped entry point would 404 on a module and boot to a "
            f"blank page: {leftovers}"
        )
    main_path.write_text(rewritten, encoding="utf-8")
    full_map["js"] = new_js_dir
    print(f"  js/ -> {new_js_dir} ({n_specifiers} specifiers rewritten)")

    # 6. main.js (last so its hash captures the final shipped JS,
    #    including the rewritten module directory name).
    new_main = _hashed_name(main_path)
    main_path.rename(DIST / new_main)
    full_map["main.js"] = new_main

    # 7. Rewrite index.html with hashed references and inline
    #    asset-manifest + bootstrap blocks.
    index_path = DIST / "index.html"
    html = index_path.read_text(encoding="utf-8")
    html = html.replace(
        '<link rel="stylesheet" href="theme.css">',
        f'<link rel="stylesheet" href="{full_map["theme.css"]}">',
    )
    html = html.replace(
        '<link rel="stylesheet" href="layout.css">',
        f'<link rel="stylesheet" href="{full_map["layout.css"]}">',
    )
    html = html.replace(
        '<link rel="stylesheet" href="style.css">',
        f'<link rel="stylesheet" href="{full_map["style.css"]}">',
    )
    # Overlap mandatory cold-start assets with the wasm fetch already
    # declared in index.html: python_bundle.zip, inventories manifest,
    # the IPA font (avoiding late layout shift), and modulepreloads for
    # the entire ES-module graph (flattening the 3-level import chain
    # into a single parallel burst).
    preload_tags = [
        (
            '<link rel="preload" as="fetch" crossorigin '
            'type="application/zip" '
            f'href="{full_map["python_bundle.zip"]}">'
        ),
        (
            '<link rel="preload" as="fetch" crossorigin '
            'type="application/json" '
            f'href="{runtime_map["inventories_manifest"]}">'
        ),
    ]
    if new_font_name:
        preload_tags.append(
            '<link rel="preload" as="font" type="font/woff2" crossorigin '
            f'href="{new_font_name}">'
        )
    preload_tags.append(
        f'<link rel="modulepreload" href="{full_map["main.js"]}">'
    )
    js_dir_hashed = DIST / new_js_dir
    for mod_path in sorted(js_dir_hashed.glob("*.js")):
        rel_mod = f"{new_js_dir}/{mod_path.name}"
        preload_tags.append(f'<link rel="modulepreload" href="{rel_mod}">')
    html = html.replace(
        "</head>",
        "\n".join(preload_tags) + "\n</head>",
    )
    # ``type="application/json"`` is non-executable data, so CSP
    # ``script-src 'self'`` applies without 'unsafe-inline'.
    runtime_block = (
        '<script id="asset-manifest" type="application/json">'
        + _json_for_script(runtime_map, separators=(",", ":"))
        + "</script>"
    )
    # Bake the mode status-bar messages from ``mode_logic.py``
    # straight into the HTML so the JS pre-bridge fallback reads
    # the canonical Python output instead of carrying a literal
    # that can drift.
    status_text_payload = _build_status_text_payload()
    status_block = (
        '<script id="status-text" type="application/json">'
        + _json_for_script(
            status_text_payload,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        + "</script>"
    )
    # Segments-pane help-window copy (same source the desktop imports).
    help_text_block = (
        '<script id="help-text" type="application/json">'
        + _json_for_script(
            _build_help_text_payload(),
            separators=(",", ":"),
            ensure_ascii=False,
        )
        + "</script>"
    )
    # Bake the no-engine status string into the <span id="statusbar">
    # default so the pre-JS HTML carries the SAME literal the JS
    # ``statusTextForMode(...)`` returns. ``mode_status_text`` is the
    # single source of truth; the source ``index.html`` ships a
    # matching placeholder so the page reads sensibly even if served
    # raw, but this substitution is what guarantees parity after a
    # future change to the shared string. The presence check asserts
    # the placeholder block exists at all; if a future ``index.html``
    # edit drops the block, the bake fails loudly instead of producing
    # silently empty status text.
    statusbar_marker = '<span id="statusbar" class="statusbar-message">'
    if statusbar_marker not in html:
        raise RuntimeError(
            "index.html is missing the statusbar marker"
            f" {statusbar_marker!r}; build.py needs it to bake the"
            " shared no-engine text. Either restore the marker or"
            " update the substitution pattern."
        )
    # Replace whatever placeholder text the source carries with the
    # canonical shared string. Uses a regex to span from the marker
    # to the closing </span>.
    statusbar_text = html_escape(status_text_payload["no_engine"])
    html = re.sub(
        re.escape(statusbar_marker) + r"[^<]*</span>",
        lambda _m: statusbar_marker + statusbar_text + "</span>",
        html,
        count=1,
    )

    # Bake the setup-dialog title + name placeholder from
    # ``phonology_shared/editor/setup.py`` so the desktop dialog and
    # the web modal cannot drift on these strings.
    inv_setup = _load_inventory_setup_module()

    def _bake(label: str, pattern: str, replacement: str) -> None:
        nonlocal html
        escaped = html_escape(replacement, quote=True)

        def _repl(m: re.Match[str]) -> str:
            return m.group(1) + escaped + m.group(2)

        new_html, n = re.subn(pattern, _repl, html, count=1)
        if n != 1:
            raise RuntimeError(
                f"index.html bake for {label!r} matched {n} sites"
                " (expected 1); the source HTML structure has drifted"
                " from the regex in build.py. Update build.py to match."
            )
        html = new_html

    _bake(
        "setup-dialog-title",
        r'(<div class="dialog-title" id="setup-dialog-title">)[^<]*(</div>)',
        inv_setup.SETUP_DIALOG_TITLE,
    )
    _bake(
        "setup-name-placeholder",
        r'(id="setup-name-input"[^>]*?placeholder=")[^"]*(")',
        inv_setup.SETUP_NAME_PLACEHOLDER,
    )
    # Theme + colorblind toggles. Both UIs render identical wording
    # via ``mode_logic.theme_toggle_tooltip`` /
    # ``palette_toggle_tooltip``. The HTML carries the initial
    # (light, standard) labels; ``wireThemeToggle`` /
    # ``wireColorblindToggle`` swap them on toggle by reading
    # the same baked STATUS_TEXT keys.
    _bake(
        "cb-btn-aria-label",
        r'(id="cb-btn"[^>]*?aria-label=")[^"]*(")',
        status_text_payload["palette_to_colorblind"],
    )
    _bake(
        "cb-btn-title",
        r'(id="cb-btn"[^>]*?title=")[^"]*(")',
        status_text_payload["palette_to_colorblind"],
    )
    _bake(
        "theme-btn-aria-label",
        r'(id="theme-btn"[^>]*?aria-label=")[^"]*(")',
        status_text_payload["theme_to_dark"],
    )
    _bake(
        "theme-btn-title",
        r'(id="theme-btn"[^>]*?title=")[^"]*(")',
        status_text_payload["theme_to_dark"],
    )
    # Same inline-JSON pattern as the status block. JS reads
    # ``LIMITS.max_inventory_file_bytes`` for the upload pre-check
    # so the cap matches the engine's post-check at every build.
    limits_block = (
        '<script id="limits" type="application/json">'
        + _json_for_script(_build_limits_payload(), separators=(",", ":"))
        + "</script>"
    )
    # Vowel-chart visual constants the JS renderer consumes at
    # runtime (silhouette corner radius, stack-density thresholds,
    # the legibility floor). The CSS-only values ride in layout.css
    # as ``--vowel-*`` vars; this block carries the numbers main.js
    # needs at runtime.
    chart_style_mod = _load_chart_style_module()
    from phonology_shared.chart.vowel_space_geometry import (
        DENSITY_TIER_DENSE_THRESHOLD,
        DENSITY_TIER_ULTRA_THRESHOLD,
    )
    from phonology_shared.presentation.chart_style import (
        VOWEL_H_DENSITY_TIER_DENSE_THRESHOLD,
        VOWEL_H_DENSITY_TIER_ULTRA_THRESHOLD,
    )

    chart_style_block = (
        '<script id="chart-style" type="application/json">'
        + _json_for_script(
            {
                "silhouette_corner_radius_frac": (
                    chart_style_mod.VOWEL_SILHOUETTE_CORNER_RADIUS_FRAC
                ),
                # Stack-density thresholds; the per-tier heights ride
                # in layout.css as ``--vowel-cell-dense-h`` /
                # ``--vowel-cell-ultra-h``. Relayed so main.js's
                # tier choice and the shared geometry's
                # natural-height math read the same ladder.
                "vowel_cell_dense_threshold": (DENSITY_TIER_DENSE_THRESHOLD),
                "vowel_cell_ultra_threshold": (DENSITY_TIER_ULTRA_THRESHOLD),
                # Horizontal density thresholds for wide pills.
                # Relayed so the JS renderer's data-cell-density
                # tier choice for a PAIR / single-row CONTRAST_SET
                # cell matches the ``chart_style.effective_button_
                # width_px`` ladder the shrink solver read.
                "vowel_h_dense_threshold": (
                    VOWEL_H_DENSITY_TIER_DENSE_THRESHOLD
                ),
                "vowel_h_ultra_threshold": (
                    VOWEL_H_DENSITY_TIER_ULTRA_THRESHOLD
                ),
                # Legibility floor for the render-time slot clamp
                # (``_refreshVowelStackClamp``); below it, scrolling
                # beats shrinking.
                "vowel_btn_min_h_px": chart_style_mod.VOWEL_BTN_MIN_H_PX,
            },
            separators=(",", ":"),
        )
        + "</script>"
    )
    bootstrap_block = ""
    bootstrap_path = DIST / "bootstrap.json"
    if bootstrap_path.exists():
        compact = _json_for_script(
            json.loads(bootstrap_path.read_text(encoding="utf-8")),
            separators=(",", ":"),
            ensure_ascii=False,
        )
        bootstrap_block = (
            '<script id="bootstrap" type="application/json">'
            + compact
            + "</script>"
        )
        # Already inlined in index.html; drop the loose file so it is
        # not shipped or precached twice.
        bootstrap_path.unlink()
    html = html.replace(
        '<script type="module" src="main.js"></script>',
        (
            f"{runtime_block}\n"
            + f"{status_block}\n"
            + f"{help_text_block}\n"
            + f"{limits_block}\n"
            + f"{chart_style_block}\n"
            + (f"{bootstrap_block}\n" if bootstrap_block else "")
            + f'<script type="module" src="{full_map["main.js"]}"></script>'
        ),
    )
    index_path.write_text(html, encoding="utf-8")

    # 7. Standalone asset manifest for diagnostics + CI checks.
    (DIST / "asset-manifest.json").write_text(
        json.dumps(
            {"schema": 1, "assets": full_map},
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"  {len(full_map)} assets hashed")


def write_service_worker() -> None:
    """Stamp the service worker template with this build's
    precache list and a build-id derived from those file contents.

    The SW lives at a stable URL (``sw.js``, unhashed) because
    browsers identify service workers by URL. Its content changes
    per build, triggering update detection. CDN-hosted Pyodide
    assets are NOT precached: a transient CDN failure during
    install would brick the SW. They're cached on first fetch.
    """
    print("Writing service worker...")
    template = (WEB_DIR / "sw.js").read_text(encoding="utf-8")

    SKIP_NAMES = {
        "sw.js",
        ".nojekyll",
        "asset-manifest.json",
        "og-image.png",
        "sitemap.xml",
    }
    # PHOIBLE data (~5 MB) and index (~1 MB) files are lazy-loaded on
    # demand; precaching them would force every visitor to download
    # ~6 MB during the SW install even if they never click the PHOIBLE
    # picker. Non-default bundled inventories are likewise cached on
    # first selection via sw.js's cache-first rule, keeping SW install
    # focused on the core app shell and default inventory.
    LAZY_PREFIXES = ("phoible_data.", "phoible_index.")
    from phonology_shared.presentation.constants import (
        DEFAULT_INVENTORY_STEM,
    )

    default_inv_prefix = f"inventories/{DEFAULT_INVENTORY_STEM}."
    precache = ["./", "./index.html"]
    for path in sorted(DIST.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(DIST).as_posix()
        if rel in SKIP_NAMES:
            continue
        if any(rel.startswith(p) for p in LAZY_PREFIXES):
            continue
        if rel.startswith("inventories/") and not rel.startswith(
            default_inv_prefix
        ):
            continue
        precache.append(f"./{rel}")
    precache = sorted(set(precache))

    # Hash the precache paths together with their file contents so
    # changing any shipped file (including unhashed ones like LICENSE
    # or NOTICE) bumps the build id, renames the cache, and triggers
    # the SW's activate-time old-cache cleanup.
    digest_pairs: list[tuple[str, str]] = []
    for entry in precache:
        rel = entry.removeprefix("./")
        if not rel:
            continue
        file_hash = hashlib.sha256((DIST / rel).read_bytes()).hexdigest()
        digest_pairs.append((rel, file_hash))
    build_id = hashlib.sha256(
        json.dumps(digest_pairs).encode(),
    ).hexdigest()[:10]

    sw_text = template.replace('"__BUILD_ID__"', json.dumps(build_id))
    sw_text = sw_text.replace("__PRECACHE_LIST__", json.dumps(precache))
    (DIST / "sw.js").write_text(sw_text, encoding="utf-8")
    print(f"  build_id={build_id}, {len(precache)} files precached")


def write_pages_no_jekyll() -> None:
    """Disable GitHub Pages' default Jekyll processing.

    Without this, files starting with ``_`` are filtered out;
    Pyodide's runtime files use that prefix.
    """
    (DIST / ".nojekyll").write_text("")


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
    clean_dist()
    # Bake both snapshots BEFORE the shared mirror step so the
    # generated JSON travels into ``dist/shared/`` alongside the
    # rest of the package. PHOIBLE's data file is excluded from
    # the zip bundle (see write_python_bundle) and copied to dist/
    # separately by copy_phoible_data_asset for lazy-load.
    bake_panphon_table()
    bake_phoible_tables()
    copy_shared_sources()
    copy_static_assets()
    generate_theme_css()
    generate_layout_css()
    copy_inventories()
    write_python_bundle()
    copy_phoible_data_asset()
    copy_phoible_index_asset()
    copy_ipa_font_asset()
    write_bootstrap()
    hash_assets()
    write_service_worker()
    write_pages_no_jekyll()

    print(f"\nBuild complete: {DIST}")
    print("Serve locally with:")
    print(f"  cd {DIST} && python -m http.server 8000")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
