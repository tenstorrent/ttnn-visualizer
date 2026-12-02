// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { Component, ReactNode, Suspense } from 'react';
import { cleanup, render, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
    CHUNK_RELOAD_AT_KEY,
    importWithReload,
    lazyWithReload,
    prefetchChunk,
    reloadAfterChunkError,
} from '../src/libs/lazyWithReload';

const PENDING = Symbol('pending');

// Settles with the promise's outcome, or PENDING if it is still unsettled after the queue drains.
const settleOrPending = <T,>(promise: Promise<T>) =>
    Promise.race([
        promise,
        new Promise<typeof PENDING>((resolve) => {
            setTimeout(() => resolve(PENDING), 0);
        }),
    ]);

// Stands in for the router's root errorElement, which is where a page's load failure ends up
class ErrorPageStandIn extends Component<{ children: ReactNode }, { message: string | null }> {
    override state = { message: null };

    static getDerivedStateFromError(error: Error) {
        return { message: error.message };
    }

    override render() {
        return this.state.message === null ? this.props.children : <p role='alert'>{this.state.message}</p>;
    }
}

beforeEach(() => sessionStorage.clear());

afterEach(() => {
    cleanup();
    vi.restoreAllMocks();
});

describe('reloadAfterChunkError', () => {
    it('reloads on the first failure and records when', () => {
        const reload = vi.fn();

        expect(reloadAfterChunkError(reload, 1_000_000)).toBe(true);

        expect(reload).toHaveBeenCalledOnce();
        expect(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY)).toBe('1000000');
    });

    it('does not reload while the browser is offline, leaving the error to ErrorPage', () => {
        vi.spyOn(navigator, 'onLine', 'get').mockReturnValue(false);
        const reload = vi.fn();

        expect(reloadAfterChunkError(reload, 1_000_000)).toBe(false);

        expect(reload).not.toHaveBeenCalled();
        expect(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY)).toBeNull();
    });

    it('reloads at most once a minute, so a chunk missing for good cannot loop', () => {
        const reload = vi.fn();

        expect(reloadAfterChunkError(reload, 1_000_000)).toBe(true);
        expect(reloadAfterChunkError(reload, 1_030_000)).toBe(false);
        expect(reloadAfterChunkError(reload, 1_061_000)).toBe(true);

        expect(reload).toHaveBeenCalledTimes(2);
    });

    it('reloads again once a full minute has passed', () => {
        const reload = vi.fn();

        reloadAfterChunkError(reload, 1_000_000);

        expect(reloadAfterChunkError(reload, 1_060_000)).toBe(true);
    });

    it('reloads when the stored time is unreadable', () => {
        sessionStorage.setItem(CHUNK_RELOAD_AT_KEY, 'garbage');
        const reload = vi.fn();

        expect(reloadAfterChunkError(reload, 1_000_000)).toBe(true);
    });

    // Without storage it can't bound the reloads, so it leaves the error to ErrorPage instead
    it('does not reload where storage is blocked', () => {
        vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => {
            throw new DOMException('The operation is insecure.', 'SecurityError');
        });
        const reload = vi.fn();

        expect(reloadAfterChunkError(reload, 1_000_000)).toBe(false);
        expect(reload).not.toHaveBeenCalled();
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

describe('lazyWithReload', () => {
    const renderLazy = (Lazy: ReturnType<typeof lazyWithReload>) =>
        render(
            <ErrorPageStandIn>
                <Suspense fallback={<p>Loading</p>}>
                    <Lazy />
                </Suspense>
            </ErrorPageStandIn>,
        );

    // jsdom's location can't be spied on, so the reload shows as the time it stores first
    it('keeps the fallback up, rather than showing the error, while the tab reloads', async () => {
        const Lazy = lazyWithReload(() => Promise.reject(new TypeError('Failed to fetch')));

        renderLazy(Lazy);
        await new Promise((resolve) => {
            setTimeout(resolve, 0);
        });

        expect(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY)).not.toBeNull();
        expect(screen.getByText('Loading')).toBeInTheDocument();
        expect(screen.queryByRole('alert')).toBeNull();
    });

    it('hands the error to the error page once it has already reloaded', async () => {
        sessionStorage.setItem(CHUNK_RELOAD_AT_KEY, String(Date.now()));
        vi.spyOn(console, 'error').mockImplementation(() => {});
        const Lazy = lazyWithReload(() => Promise.reject(new TypeError('Failed to fetch')));

        renderLazy(Lazy);

        expect(await screen.findByRole('alert')).toHaveTextContent('Failed to fetch');
    });
});

describe('prefetchChunk', () => {
    it('drops a failure rather than reloading the tab', async () => {
        prefetchChunk(() => Promise.reject(new TypeError('Failed to fetch')));
        await new Promise((resolve) => {
            setTimeout(resolve, 0);
        });

        expect(sessionStorage.getItem(CHUNK_RELOAD_AT_KEY)).toBeNull();
    });
});
