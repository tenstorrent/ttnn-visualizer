// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { beforeEach, describe, expect, it, vi } from 'vitest';
import { CHUNK_RELOAD_AT_KEY, importWithReload, reloadAfterChunkError } from '../src/libs/lazyWithReload';

const PENDING = Symbol('pending');

// Settles with the promise's outcome, or PENDING if it is still unsettled after the queue drains.
const settleOrPending = <T>(promise: Promise<T>) =>
    Promise.race([
        promise,
        new Promise<typeof PENDING>((resolve) => {
            setTimeout(() => resolve(PENDING), 0);
        }),
    ]);

beforeEach(() => sessionStorage.clear());

describe('reloadAfterChunkError', () => {
    it('reloads on the first failure and records when', () => {
        const reload = vi.fn();

        expect(reloadAfterChunkError(reload, 1_000_000)).toBe(true);

        expect(reload).toHaveBeenCalledOnce();
        expect(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY)).toBe('1000000');
    });

    it('reloads at most once a minute, so a chunk missing for good cannot loop', () => {
        const reload = vi.fn();

        expect(reloadAfterChunkError(reload, 1_000_000)).toBe(true);
        expect(reloadAfterChunkError(reload, 1_030_000)).toBe(false);
        expect(reloadAfterChunkError(reload, 1_061_000)).toBe(true);

        expect(reload).toHaveBeenCalledTimes(2);
    });
});

describe('importWithReload', () => {
    it('passes a successful import through without reloading', async () => {
        const reload = vi.fn();

        await expect(importWithReload(() => Promise.resolve({ default: 'page' }), reload)).resolves.toEqual({
            default: 'page',
        });

        expect(reload).not.toHaveBeenCalled();
    });

    it('stays pending while the tab reloads, so Suspense keeps what it shows', async () => {
        const reload = vi.fn();

        const outcome = await settleOrPending(importWithReload(() => Promise.reject(new TypeError('fetch')), reload));

        expect(outcome).toBe(PENDING);
        expect(reload).toHaveBeenCalledOnce();
    });

    it('rethrows once it has already reloaded, so the error reaches ErrorPage', async () => {
        sessionStorage.setItem(CHUNK_RELOAD_AT_KEY, String(Date.now()));
        const reload = vi.fn();
        const error = new TypeError('Failed to fetch dynamically imported module');

        await expect(importWithReload(() => Promise.reject(error), reload)).rejects.toBe(error);

        expect(reload).not.toHaveBeenCalled();
    });
});
