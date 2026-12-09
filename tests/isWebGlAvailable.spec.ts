// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { afterEach, describe, expect, it, vi } from 'vitest';

afterEach(() => {
    vi.restoreAllMocks();
    vi.resetModules();
});

const loadIsWebGlAvailable = async () => (await import('../src/functions/isWebGlAvailable')).default;

describe('isWebGlAvailable', () => {
    it('is false where a canvas gives no WebGL context', async () => {
        vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null);

        expect((await loadIsWebGlAvailable())()).toBe(false);
    });

    it('is false where asking for a context throws', async () => {
        vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockImplementation(() => {
            throw new Error('blocked');
        });

        expect((await loadIsWebGlAvailable())()).toBe(false);
    });

    it('is true where it gets one, releases the probe context and probes only once', async () => {
        const loseContext = vi.fn();
        const getContext = vi
            .spyOn(HTMLCanvasElement.prototype, 'getContext')
            .mockReturnValue({ getExtension: () => ({ loseContext }) } as unknown as RenderingContext);
        // A spy on a method an earlier test spied on keeps that test's calls.
        getContext.mockClear();
        const isWebGlAvailable = await loadIsWebGlAvailable();

        expect(isWebGlAvailable()).toBe(true);
        expect(isWebGlAvailable()).toBe(true);
        expect(getContext).toHaveBeenCalledTimes(1);
        expect(loseContext).toHaveBeenCalledTimes(1);
    });
});
