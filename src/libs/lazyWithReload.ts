// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { ComponentType, lazy } from 'react';

export const CHUNK_RELOAD_AT_KEY = 'chunkReloadAt';
const CHUNK_RELOAD_COOLDOWN_MS = 60_000;

/**
 * Reloads the tab after a code chunk fails to load, as it does when a tab left open across a
 * deploy asks for a content hash the server no longer has. The fresh page asks for the new hashes.
 * It reloads at most once a minute, so a chunk that is missing for good, or a module that throws on
 * evaluation, lands on `ErrorPage` instead of looping. A timestamp rather than a flag, so nothing
 * has to clear it and a second deploy later in the same tab recovers too.
 * @returns whether the tab is reloading.
 */
export const reloadAfterChunkError = (
    reload: () => void = () => window.location.reload(),
    now: number = Date.now(),
): boolean => {
    const lastReloadAt = Number(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY));

    if (lastReloadAt && now - lastReloadAt < CHUNK_RELOAD_COOLDOWN_MS) {
        return false;
    }

    sessionStorage.setItem(CHUNK_RELOAD_AT_KEY, String(now));
    reload();

    return true;
};

/**
 * Runs a dynamic import, reloading the tab once if it fails. While the tab reloads the promise never
 * settles, so a `Suspense` boundary keeps showing what it shows rather than flashing `ErrorPage`.
 *
 * Every rejection counts as a chunk failure: browsers word a failed module fetch differently, and a
 * module that throws on evaluation costs only one extra reload. There is deliberately no
 * `vite:preloadError` listener, although Vite's documentation suggests one: Vite's preload helper
 * rethrows into this same promise after dispatching it, so a listener would handle the failure twice.
 */
export const importWithReload = <T>(factory: () => Promise<T>, reload?: () => void): Promise<T> =>
    factory().catch((error: unknown) => {
        if (reloadAfterChunkError(reload)) {
            return new Promise<T>(() => {});
        }

        throw error;
    });

/**
 * `React.lazy` that reloads the tab once when the chunk fails to load. Pages render through
 * `useRoutes` in `ModalAwareOutlet`, which adds no per-route error boundary, so a rejection that
 * reached React would replace the whole app with `ErrorPage`.
 */
// eslint-disable-next-line @typescript-eslint/no-explicit-any -- matches React.lazy's own constraint; props are inferred from T
export const lazyWithReload = <T extends ComponentType<any>>(factory: () => Promise<{ default: T }>) =>
    lazy(() => importWithReload(factory));
