# SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
# Required Notice: Copyright 2026 John Winstead,
# https://github.com/jhnwnstd/phono-feature
"""Desktop-side :py:class:`FeatureProvider` registry.

Holds desktop-only implementations of the
:py:mod:`phonology_shared.editor.providers` Protocol. Each provider
ships with a lazy import so a desktop install without the optional
dependency stays usable; the registry probes module availability with
:py:func:`importlib.util.find_spec` rather than swallowing
``ImportError`` at construction.

Provider instances are cached at module scope. The PanPhon
``FeatureTable`` reads ``ipa_all.csv`` into a pandas DataFrame and walks
~32k rows during construction (~2 s on a typical desktop);
re-constructing for every InputDialog open turned every "New" click in
the Editor into a multi-second stall. The cache pays the cost once on
first use and serves every subsequent dialog open in microseconds.

Web client-side providers (when they exist) live under ``web/`` and
implement the same shared Protocol; the dialog code is agnostic to which
side instantiated the provider as long as it implements ``name``,
``version``, ``feature_names``, ``display_label``, and ``generate``.
"""

from __future__ import annotations

import functools
import importlib.util
import threading

from phonology_shared.editor.providers import FeatureProvider


class _LockedPanPhonCache:
    """Thread-safe single-entry cache for the PanPhon provider.

    ``functools.lru_cache`` does not hold its lock across the wrapped
    builder call, so concurrent first calls (e.g. startup prewarm and
    an immediate Editor New click) would construct the ~2 s table
    twice. Guarding misses with a dedicated lock serialises the build
    while preserving ``cache_clear`` / ``cache_info``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._cached = functools.lru_cache(maxsize=1)(self._build)

    @staticmethod
    def _build() -> FeatureProvider | None:
        if importlib.util.find_spec("panphon") is None:
            return None
        from phonology_features.providers.panphon_provider import (
            PanPhonFeatureProvider,
        )

        return PanPhonFeatureProvider()

    def __call__(self) -> FeatureProvider | None:
        """Lazily construct (and cache) the PanPhon provider.

        First call pays the ~2 s panphon-data-load cost; subsequent
        calls return the same instance in O(1). Returns ``None`` when
        the optional ``panphon`` package is not installed.

        The provider holds no per-inventory state, so sharing one
        instance across every dialog open is safe; ``generate(...)``
        is read-only against ``self._ft``.
        """
        if self._cached.cache_info().currsize > 0:
            return self._cached()
        with self._lock:
            return self._cached()

    def cache_clear(self) -> None:
        with self._lock:
            self._cached.cache_clear()

    def cache_info(self) -> functools._CacheInfo:
        return self._cached.cache_info()


_panphon_instance = _LockedPanPhonCache()


def available_providers() -> list[FeatureProvider]:
    """Return every :py:class:`FeatureProvider` whose backing
    dependency is installed.

    Order is stable across calls. After the first call the
    underlying instance is cached, so subsequent calls cost
    nothing measurable.
    """
    inst = _panphon_instance()
    return [inst] if inst is not None else []


def prewarm_in_background() -> None:
    """Kick off a daemon thread that constructs the cached provider.

    Without this call the first ``available_providers()`` invocation
    (typically from the first Editor ``New`` click) blocks the UI thread
    for ~2 s while ``panphon.FeatureTable()`` walks ``ipa_all.csv`` into a
    pandas DataFrame. Running that construction off the UI thread at app
    startup means the cache is warm by the time the user gets to the
    dialog; the first click then completes in microseconds like every
    subsequent one.

    Thread-safe via ``_LockedPanPhonCache``'s dedicated lock: if the
    user clicks New before the background thread completes, the UI
    thread blocks on the same lock and receives the eventual result
    (no duplicate construction). If the user never opens the Editor,
    the daemon thread quietly finishes its work and exits with the
    process.

    Idempotent: subsequent calls return immediately because the cache is
    already populated.
    """
    if _panphon_instance.cache_info().currsize > 0:
        return
    threading.Thread(
        target=_prewarm_worker,
        name="panphon-prewarm",
        daemon=True,
    ).start()


def _prewarm_worker() -> None:
    """Body of the prewarm daemon thread.

    Swallows any construction failure so a dying background thread never
    prints an unhandled-exception trace. The most likely failure is an
    ``atexit``/import race when the user quits within the ~2 s panphon
    load window (the interpreter begins shutting down while pandas/numpy
    are still importing). ``lru_cache`` does not memoize exceptions, so a
    failed prewarm simply leaves the first real ``available_providers()``
    call to retry on the UI thread.
    """
    try:
        _panphon_instance()
    except Exception:
        # Background prewarm only: there is no user-facing surface to
        # report to here, and a real failure resurfaces (handled) on the
        # next on-demand provider construction.
        pass
