// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Required Notice: Copyright 2026 John Winstead, https://github.com/jhnwnstd/phono-feature
/**
 * Event wiring: inventory picker, analysis tabs, clear buttons, class
 * filter, click delegation, spillover resize, service worker and the
 * help windows.
 *
 * Top tier below the entry point. Nothing imports it except
 * ``main.js``, ``boot.js`` and ``io.js``.
 */
import {
    _applyFeatureRowStates,
    _applySegmentStates,
    _restoreFeatureQueryMarkers,
    activateAnalysisTab,
    activateMode,
    applyFeatureFilter,
    completeNaturalClass,
    getActiveAnalysisPanel,
    hasActiveSelection,
    onFeatureClicked,
    onSegmentClicked,
    refreshAnalysisSpecRowsIfNeeded,
    restoreClearUndo,
    runAnalysis,
    saveClearUndo,
    syncAnalysisActionButtons,
    syncUndoButtons,
} from "./analysis.js";
import { MODE, _formatTpl, emptyFeatureSpec, makeOption } from "./config.js";
import {
    STATUS_KIND,
    bridgeErrorMessage,
    callBridge,
    flashStatus,
    nodes,
    setStatus,
} from "./infra.js";
import { applyInventoryInfo, loadBundledInventory } from "./inventory.js";
import { closeDialog, showHelp } from "./measure.js";
import {
    applySegmentFilter,
    onClassPopoverChange,
    positionClassPopover,
    relayoutSegments,
    toggleClassPopover,
} from "./segments.js";
import { BUNDLED_INVENTORIES, pickDefaultInventory, state } from "./state.js";


// Option-value prefix marking the session's PHOIBLE entries in the
// toolbar dropdown. Distinct from every bundled inventory file
// path so the change handler can disambiguate.
const PHOIBLE_OPTION_PREFIX = "phoible:";

/** Session cache of PHOIBLE-loaded inventories shown in the
 *  toolbar dropdown: inventory id -> display name. Rendered as a
 *  "PHOIBLE" optgroup at the END of the picker so a once-searched
 *  inventory reloads without reopening the picker dialog, while
 *  staying visually apart from (not interspersed with) the bundled
 *  entries; saving it locally produces a regular entry through the
 *  normal flows. Not persisted across page loads. */
const phoibleDropdownEntries = new Map();

/** Rebuild the dropdown's "PHOIBLE" optgroup from the session
 *  cache. Re-appending an existing group moves it back to the end
 *  after a full picker rebuild. */
function renderPhoibleDropdownGroup() {
    const picker = nodes.inventoryPicker;
    let group = picker.querySelector("optgroup[data-phoible]");
    if (!phoibleDropdownEntries.size) {
        if (group) group.remove();
        return;
    }
    if (!group) {
        group = document.createElement("optgroup");
        group.setAttribute("data-phoible", "true");
        group.label = "PHOIBLE";
    }
    group.innerHTML = "";
    for (const [id, name] of phoibleDropdownEntries) {
        group.appendChild(makeOption(PHOIBLE_OPTION_PREFIX + id, name));
    }
    picker.appendChild(group);
}

/** Cache a picker-loaded PHOIBLE inventory in the dropdown and
 *  select its entry. Idempotent per inventory id. */
export function addPhoibleDropdownEntry(inventoryId, name) {
    phoibleDropdownEntries.set(String(inventoryId), name);
    renderPhoibleDropdownGroup();
    nodes.inventoryPicker.value = PHOIBLE_OPTION_PREFIX + inventoryId;
}

export function wireInventoryPicker() {
    nodes.inventoryPicker.addEventListener("change", async () => {
        const value = nodes.inventoryPicker.value;
        if (value.startsWith(PHOIBLE_OPTION_PREFIX)) {
            // Session PHOIBLE entry: reload through the bridge.
            // The data payload is already in memory, so this is a
            // cheap re-materialisation, not a new search or fetch.
            const id = value.slice(PHOIBLE_OPTION_PREFIX.length);
            try {
                const info = callBridge("load_phoible_inventory", id);
                applyInventoryInfo(info);
                setStatus(info.status || `Loaded ${info.name}.`);
            } catch (e) {
                // bridgeErrorMessage extracts the clean last line; a raw
                // PythonError.message would dump the whole traceback.
                setStatus(
                    bridgeErrorMessage(e, "Could not load inventory."),
                    STATUS_KIND.error,
                );
            }
            return;
        }
        const item = BUNDLED_INVENTORIES.find((i) => i.file === value);
        if (item) {
            // loadBundledInventory fetches the asset; without this
            // try/catch a transient fetch failure (offline, SW miss)
            // would be an unhandled rejection with no user feedback,
            // leaving the dropdown showing an inventory the engine
            // never loaded.
            try {
                await loadBundledInventory(item);
            } catch (e) {
                setStatus(
                    `Could not load ${item.label}: `
                    + bridgeErrorMessage(e, "load failed"),
                    STATUS_KIND.error,
                );
            }
        }
    });
}

export function populateInventoryPicker() {
    const picker = nodes.inventoryPicker;
    picker.innerHTML = "";
    for (const item of BUNDLED_INVENTORIES) {
        const opt = makeOption(item.file, item.label);
        // Aria-label augments the visible label with the segment
        // + feature counts so screen reader users hear the same
        // metadata sighted users can glean from the status bar
        // after a load.
        const segs = item.segment_count;
        const feats = item.feature_count;
        if (typeof segs === "number" && typeof feats === "number") {
            opt.setAttribute(
                "aria-label",
                `${item.label}, ${segs} segments, ${feats} features`,
            );
        }
        picker.appendChild(opt);
    }
    // Re-append the session PHOIBLE group after the rebuild wiped
    // the picker's children.
    renderPhoibleDropdownGroup();
    // Sync the picker's selected value to the preferred default.
    // Without this the browser auto-selects <option>[0] while
    // pickDefaultInventory loads a different inventory into the
    // engine; the dropdown label and engine state disagree.
    const preferred = pickDefaultInventory(BUNDLED_INVENTORIES);
    if (preferred) picker.value = preferred.file;
}

/** Wire the three analysis-tab buttons. Click-to-activate, with a
 *  no-op when the user clicks the already-active or a disabled tab.
 *  Tab content and the contrasts-enabled flag come from the shared
 *  Python view-model; this is purely the click-routing layer. */
export function wireAnalysisTabs() {
    const targets = [
        ["class", nodes.analysisTabClass],
        ["features", nodes.analysisTabFeatures],
        ["contrasts", nodes.analysisTabContrasts],
    ];
    for (const [name, btn] of targets) {
        btn.addEventListener("click", () => {
            if (btn.disabled) return;
            if (btn.getAttribute("aria-selected") === "true") return;
            activateAnalysisTab(name);
        });
    }
    if (nodes.analysisCompleteBtn) {
        nodes.analysisCompleteBtn.addEventListener("click", () => {
            completeNaturalClass();
        });
    }
    if (nodes.analysisCopyBtn) {
        nodes.analysisCopyBtn.addEventListener("click", () => {
            const panel = getActiveAnalysisPanel();
            if (!panel) return;
            const text = (panel.innerText || panel.textContent || "")
                .replace(/\u2212/g, "-")
                .replace(/\r\n/g, "\n")
                .replace(/\n{3,}/g, "\n\n")
                .trim();
            if (!text) return;
            copyTextToClipboard(
                text,
                () => flashStatus(
                    "Copied analysis to clipboard", STATUS_KIND.success,
                ),
                () => flashStatus(
                    "Could not copy analysis to clipboard", STATUS_KIND.error,
                ),
            );
        });
    }
}

export function wireClearButtons() {
    // Wipe state synchronously before triggering the mode switch so
    // the user never sees a flash of prior analysis content during
    // the debounced reanalysis window.
    const wireClear = (btn, mode) =>
        btn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            saveClearUndo(mode === MODE.SEG_TO_FEAT ? "seg" : "feat");
            clearAll();
            syncUndoButtons();
            if (state.mode !== mode) {
                activateMode(mode);
            } else if (state.bridge) {
                runAnalysis();
            } else {
                syncAnalysisActionButtons();
            }
        });
    wireClear(nodes.segClearBtn, MODE.SEG_TO_FEAT);
    wireClear(nodes.featClearBtn, MODE.FEAT_TO_SEG);
    const wireUndo = (btn) => {
        if (!btn) return;
        btn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            restoreClearUndo();
        });
    };
    wireUndo(nodes.segUndoBtn);
    wireUndo(nodes.featUndoBtn);
    wireUndoShortcut();
    wireEscapeClear();
}

function _isModalOrInputActive() {
    if (document.querySelector("dialog[open]")) return true;
    if (nodes.editorView && !nodes.editorView.hidden) return true;
    if (nodes.segClassPopover && !nodes.segClassPopover.hidden) return true;
    const active = document.activeElement;
    if (
        active
        && (active.isContentEditable
            || active.matches("input, textarea, select"))
    ) {
        return true;
    }
    return false;
}

/** Restore the last cleared selection on Ctrl+Z / Cmd+Z in the main
 *  viewer when no dialog, editor, popover, or form control is active. */
function wireUndoShortcut() {
    document.addEventListener("keydown", (ev) => {
        if (ev.defaultPrevented) return;
        if (!(ev.ctrlKey || ev.metaKey) || ev.shiftKey || ev.altKey) return;
        if (ev.key !== "z" && ev.key !== "Z") return;
        if (_isModalOrInputActive()) return;
        if (!state.clear_undo) return;
        ev.preventDefault();
        restoreClearUndo();
    });
}

/** Clear the active selection on Escape in the main viewer, unless a
 *  dialog, editor, or class popover is open or focus is in a form
 *  control. */
function wireEscapeClear() {
    document.addEventListener("keydown", (ev) => {
        if (ev.key !== "Escape" || ev.defaultPrevented) return;
        if (_isModalOrInputActive()) return;
        if (!hasActiveSelection()) return;
        saveClearUndo(state.mode === MODE.SEG_TO_FEAT ? "seg" : "feat");
        clearAll();
        syncUndoButtons();
        if (state.bridge) runAnalysis();
        else syncAnalysisActionButtons();
    });
}

/** Wire the segment-class visibility popover: the header filter button
 *  toggles it, a checkbox change flips one class' visibility, and a
 *  click outside or Escape dismisses it. The popover acts purely on the
 *  cached render payload, so it needs no bridge round-trip. */
export function wireClassFilter() {
    nodes.segFilterBtn.addEventListener("click", (ev) => {
        ev.stopPropagation();
        toggleClassPopover();
    });
    nodes.segClassPopover.addEventListener("change", onClassPopoverChange);
    // Outside-press dismiss in the CAPTURE phase so it always fires,
    // even though segment buttons / the grid delegation call
    // stopPropagation in the bubble phase (which would otherwise strand
    // the popover open). A press on the button or inside the popover is
    // excluded so it does not fight the toggle / checkbox handlers.
    document.addEventListener(
        "pointerdown",
        (ev) => {
            if (nodes.segClassPopover.hidden) return;
            if (nodes.segFilterBtn.contains(ev.target)) return;
            if (nodes.segClassPopover.contains(ev.target)) return;
            toggleClassPopover(false);
        },
        true,
    );
    document.addEventListener("keydown", (ev) => {
        if (ev.key === "Escape" && !nodes.segClassPopover.hidden) {
            ev.preventDefault();
            toggleClassPopover(false);
            nodes.segFilterBtn.focus();
        }
    });
    // Keep the popover anchored to the button if the layout shifts
    // (window resize, or a pane scroll) while it is open.
    const reanchor = () => {
        if (!nodes.segClassPopover.hidden) positionClassPopover();
    };
    window.addEventListener("resize", reanchor);
    window.addEventListener("scroll", reanchor, true);
    wireFilterInputs();
}

/** Wire the Segments / Features search filter inputs and the ``/``
 *  shortcut that focuses the active pane's filter input. */
function wireFilterInputs() {
    const bind = (input, apply) => {
        if (!input) return;
        input.addEventListener("input", apply);
        input.addEventListener("keydown", (ev) => {
            if (ev.key !== "Escape") return;
            ev.preventDefault();
            ev.stopPropagation();
            input.value = "";
            apply();
            input.blur();
        });
    };
    bind(nodes.segFilterInput, applySegmentFilter);
    bind(nodes.featFilterInput, applyFeatureFilter);

    document.addEventListener("keydown", (ev) => {
        if (ev.key !== "/" || ev.defaultPrevented) return;
        if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
        if (_isModalOrInputActive()) return;
        ev.preventDefault();
        const target = state.mode === MODE.SEG_TO_FEAT
            ? nodes.segFilterInput
            : nodes.featFilterInput;
        if (target) {
            target.focus();
            target.select();
        }
    });
}

function clearAll() {
    // Clear is "make the selection empty", not a distinct UI state.
    // The analysis pane is intentionally not wiped here: the caller
    // follows up with ``activateMode`` (on a mode change) or
    // ``runAnalysis`` (same mode), and the empty-selection payload
    // from the view-model produces the default placeholder text,
    // same shape as app launch.
    state.selected_segments = [];
    state.selected_features = emptyFeatureSpec();
    state.saved_seg_state = [];
    state.saved_feat_state = emptyFeatureSpec();
    // Reset every button/row to its baseline via the same appliers the
    // analysis path uses; selected_features was already emptied above,
    // so _restoreFeatureQueryMarkers clears every row's +/- markers.
    _applySegmentStates(() => "default");
    _applyFeatureRowStates();
    _restoreFeatureQueryMarkers();
    // Clearing the selection leaves the inventory loaded, so the
    // bottom border keeps its inventory summary untouched.
}

/** Press in empty panel space activates that panel's mode.
 *  Uses ``mousedown`` (not ``click``) and accepts every button so
 *  the gesture matches the desktop's QEvent.MouseButtonPress
 *  event filter: any-button press, fires before release, no
 *  cancellable-on-drag-off behaviour. Pre-parity the web listened
 *  only for left-click on ``click`` (release-after-press), so
 *  right-clicks on empty space did nothing on web while the
 *  desktop switched modes. Right-click on empty space also gets
 *  ``preventDefault`` so the browser context menu doesn't appear
 *  over the inventory chrome. */
export function wirePanelClickMode() {
    const wireMode = (panel, mode) =>
        panel.addEventListener("mousedown", (ev) => {
            if (ev.target.closest("button, input")) return;
            if (ev.button === 2) ev.preventDefault();
            activateMode(mode);
        });
    wireMode(nodes.segPanel, MODE.SEG_TO_FEAT);
    wireMode(nodes.featPanel, MODE.FEAT_TO_SEG);
    // Right-click on empty panel space: keep the contextmenu
    // suppressed even when the mousedown handler missed (some
    // browsers fire contextmenu without a preceding mousedown).
    const blockEmptyContext = (ev) => {
        if (ev.target.closest("button, input")) return;
        ev.preventDefault();
    };
    nodes.segPanel.addEventListener("contextmenu", blockEmptyContext);
    nodes.featPanel.addEventListener("contextmenu", blockEmptyContext);
}

/**
 * Single delegated listener per container instead of one per
 * button. Fewer closures registered and a fresh inventory load
 * only rebuilds DOM, not handlers.
 */
export function wireSegmentDelegation() {
    nodes.segGrid.addEventListener("click", (ev) => {
        const btn = ev.target.closest(".seg-btn");
        if (!btn || !nodes.segGrid.contains(btn)) return;
        const seg = btn.dataset.seg;
        if (seg) onSegmentClicked(seg);
    });
    // Right-click on a segment button. Always suppress the browser
    // native context menu (no "Save image / Inspect" over the
    // inventory chrome; mirrors the desktop's
    // ``SegmentButton.contextMenuEvent`` which always calls
    // ``event.accept()``). The copy gesture only fires in
    // SEG_TO_FEAT mode; FEAT_TO_SEG is a documented no-op.
    // Pre-fix the preventDefault was nested inside the mode guard
    // so the browser menu appeared on top of the feature panel.
    nodes.segGrid.addEventListener("contextmenu", (ev) => {
        const btn = ev.target.closest(".seg-btn");
        if (!btn || !nodes.segGrid.contains(btn)) return;
        const seg = btn.dataset.seg;
        if (!seg) return;
        ev.preventDefault();
        if (state.mode !== MODE.SEG_TO_FEAT) return;
        copySegmentToClipboard(seg);
    });
}

function copyTextToClipboard(text, onOk, onFail) {
    if (navigator.clipboard && window.isSecureContext) {
        navigator.clipboard.writeText(text).then(onOk, onFail);
        return;
    }
    // Legacy fallback: stage the text in a transient textarea,
    // select it, exec the copy command, remove the textarea.
    const stage = document.createElement("textarea");
    stage.value = text;
    stage.setAttribute("readonly", "");
    stage.style.position = "fixed";
    stage.style.opacity = "0";
    document.body.appendChild(stage);
    stage.select();
    try {
        const ok = document.execCommand("copy");
        ok ? onOk() : onFail();
    } catch {
        onFail();
    } finally {
        stage.remove();
    }
}

/** Copy a segment symbol to the OS clipboard with status-bar
 *  feedback. Uses the async Clipboard API where available (HTTPS
 *  + permission grant); falls back to the document.execCommand
 *  path on older browsers / file:// contexts where the async API
 *  is blocked. Either way the user gets a status message so the
 *  copy isn't silent.
 */
function copySegmentToClipboard(seg) {
    // Source the success message from STATUS_TEXT.clipboard_copy_template
    // (baked from mode_logic.CLIPBOARD_COPY_MESSAGE_TEMPLATE) so it
    // stays in lockstep with the desktop. The failure message is
    // web-only so it stays inline.
    // Flash (not setStatus) so the copy confirmation auto-reverts to
    // the inventory summary instead of permanently replacing it.
    const onOk = () =>
        flashStatus(
            _formatTpl(
                "clipboard_copy_template",
                "Copied /{seg}/ to clipboard",
                { seg }
            ),
            STATUS_KIND.success
        );
    const onFail = () =>
        flashStatus(`Could not copy /${seg}/`, STATUS_KIND.error);
    copyTextToClipboard(seg, onOk, onFail);
}

export function wireFeatureDelegation() {
    nodes.featList.addEventListener("click", (ev) => {
        const btn = ev.target.closest(".feat-btn");
        if (!btn || !nodes.featList.contains(btn)) return;
        const row = btn.closest(".feat-row");
        const feat = row?.dataset.feat;
        const polarity = btn.dataset.polarity;
        if (feat && polarity) onFeatureClicked(feat, polarity);
    });
}

const SPILLOVER_RESIZE_DEBOUNCE_MS = 80;
const ANALYSIS_HEIGHT_KEY = "analysis_height_px";
const ANALYSIS_KEY_STEP_PX = 16;

function _readStoredAnalysisHeight() {
    try {
        const raw = localStorage.getItem(ANALYSIS_HEIGHT_KEY);
        if (raw === null) return null;
        const n = parseInt(raw, 10);
        return Number.isFinite(n) && n > 0 ? n : null;
    } catch (e) {
        console.warn(`localStorage read failed for ${ANALYSIS_HEIGHT_KEY}:`, e);
        return null;
    }
}

function _writeStoredAnalysisHeight(px) {
    try {
        if (px === null) localStorage.removeItem(ANALYSIS_HEIGHT_KEY);
        else localStorage.setItem(ANALYSIS_HEIGHT_KEY, String(Math.round(px)));
    } catch (e) {
        console.warn(`localStorage write failed for ${ANALYSIS_HEIGHT_KEY}:`, e);
    }
}

/** Wire the horizontal drag handle above ``.analysis`` for vertical
 *  resizing: pointer capture drag, ArrowUp/ArrowDown keyboard control,
 *  double-click reset, clamped to ``[--min-analysis-h, 60vh]`` and
 *  persisted under ``analysis_height_px``. */
function wireAnalysisResizer() {
    const handle = nodes.analysisResizer;
    const pane = nodes.analysisPane;
    if (!handle || !pane) return;

    const bounds = () => {
        const minH = parseFloat(getComputedStyle(pane).minHeight) || 220;
        const maxH = Math.max(minH, Math.floor(window.innerHeight * 0.6));
        return [Math.round(minH), maxH];
    };
    const clamp = (px) => {
        const [minH, maxH] = bounds();
        return Math.max(minH, Math.min(maxH, Math.round(px)));
    };
    const syncAria = () => {
        const [minH, maxH] = bounds();
        const cur = Math.round(pane.getBoundingClientRect().height) || minH;
        handle.setAttribute("aria-valuemin", String(minH));
        handle.setAttribute("aria-valuemax", String(maxH));
        handle.setAttribute("aria-valuenow", String(cur));
    };
    const applyHeight = (px) => {
        const clamped = clamp(px);
        pane.style.setProperty("--analysis-h", `${clamped}px`);
        syncAria();
        return clamped;
    };
    const notifyLayout = () => {
        relayoutSegments();
        refreshAnalysisSpecRowsIfNeeded();
    };

    const stored = _readStoredAnalysisHeight();
    if (stored !== null) applyHeight(stored);
    else syncAria();

    let dragging = false;
    let dragStartY = 0;
    let dragStartH = 0;

    handle.addEventListener("pointerdown", (ev) => {
        if (ev.button !== 0 && ev.pointerType === "mouse") return;
        ev.preventDefault();
        dragging = true;
        dragStartY = ev.clientY;
        dragStartH = pane.getBoundingClientRect().height;
        handle.dataset.dragging = "true";
        try {
            handle.setPointerCapture(ev.pointerId);
        } catch {
            /* pointer may already be released */
        }
        handle.focus({ preventScroll: true });
    });

    handle.addEventListener("pointermove", (ev) => {
        if (!dragging) return;
        applyHeight(dragStartH + (dragStartY - ev.clientY));
    });

    const endDrag = (ev) => {
        if (!dragging) return;
        dragging = false;
        delete handle.dataset.dragging;
        if (
            ev
            && typeof handle.hasPointerCapture === "function"
            && handle.hasPointerCapture(ev.pointerId)
        ) {
            try {
                handle.releasePointerCapture(ev.pointerId);
            } catch {
                /* already released */
            }
        }
        _writeStoredAnalysisHeight(clamp(pane.getBoundingClientRect().height));
        syncAria();
        notifyLayout();
    };
    handle.addEventListener("pointerup", endDrag);
    handle.addEventListener("pointercancel", endDrag);

    handle.addEventListener("dblclick", (ev) => {
        ev.preventDefault();
        pane.style.removeProperty("--analysis-h");
        _writeStoredAnalysisHeight(null);
        syncAria();
        notifyLayout();
    });

    handle.addEventListener("keydown", (ev) => {
        if (ev.key !== "ArrowUp" && ev.key !== "ArrowDown") return;
        ev.preventDefault();
        const step = ev.shiftKey
            ? ANALYSIS_KEY_STEP_PX * 3
            : ANALYSIS_KEY_STEP_PX;
        const delta = ev.key === "ArrowUp" ? step : -step;
        const clamped = applyHeight(pane.getBoundingClientRect().height + delta);
        _writeStoredAnalysisHeight(clamped);
        notifyLayout();
    });

    window.addEventListener("resize", syncAria);
}

/** Re-run the per-group column pass + spillover rebalance on
 *  viewport resize. Debounced so a window drag doesn't trigger
 *  duplicate layouts. Delegates to ``relayoutSegments`` which
 *  handles the rAF defer + same-state early-return.
 *
 *  Also attach a ResizeObserver to the seg-panel so container-only
 *  width changes (devtools toggle, sibling pane weight shift,
 *  scrollbar appearance during Pyodide load, font-load reflow) that
 *  cross the VOWEL_STACK_W container-query threshold WITHOUT firing
 *  a window resize still re-run the layout. Without the observer,
 *  the CSS branch flips but the JS-computed grid tracks stay stale
 *  until the next window resize.
 */
export function wireSegmentSpilloverResize() {
    let timer = 0;
    const fire = () => {
        if (timer) clearTimeout(timer);
        timer = setTimeout(() => {
            timer = 0;
            relayoutSegments();
            refreshAnalysisSpecRowsIfNeeded();
        }, SPILLOVER_RESIZE_DEBOUNCE_MS);
    };
    window.addEventListener("resize", fire);
    if (typeof ResizeObserver !== "undefined") {
        if (nodes.segPanel) new ResizeObserver(fire).observe(nodes.segPanel);
        if (nodes.analysisPane) {
            new ResizeObserver(fire).observe(nodes.analysisPane);
        }
    }
    wireAnalysisResizer();
}

/**
 * Register the service worker after first load completes so the
 * registration request doesn't compete with critical-path fetches.
 * If main.js parsed slowly enough that window.load already fired,
 * register immediately instead of waiting for an event that won't
 * come.
 */
export function registerServiceWorker() {
    if (!("serviceWorker" in navigator)) return;
    const register = () => {
        navigator.serviceWorker
            .register("./sw.js", { scope: "./" })
                    .catch((e) => console.warn("SW registration failed:", e));
    };
    if (document.readyState === "complete") {
        register();
    } else {
        window.addEventListener("load", register, { once: true });
    }
}

/** Wire the SEGMENTS and FEATURES pane titles to open their help
 *  windows (the Vowels chart title is wired at chart-build time in
 *  _buildVowelChart) plus the window's Close button. */
export function wireHelp() {
    nodes.segTitle.title = "How to read the segment displays";
    nodes.segTitle.addEventListener("click", () => showHelp("segments"));
    nodes.featTitle.title = "How to read and query features";
    nodes.featTitle.addEventListener("click", () => showHelp("features"));
    nodes.helpDialogClose.addEventListener("click", () =>
        closeDialog(nodes.helpDialog));
    nodes.sourceDialogClose.addEventListener("click", () =>
        closeDialog(nodes.sourceDialog));
}
