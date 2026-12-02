// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import React from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useMlir } from '../src/hooks/useAPI';
import axiosInstance from '../src/libs/axiosInstance';
import { WHOLE_REPORT_GC_TIME_MS, applyReportQueryLifetimes } from '../src/functions/reportQueryLifetimes';
import { MLIR_QUERY_KEY } from '../src/definitions/MLIRData';
import { GraphBundle } from '../src/model/MLIRJsonModel';

vi.mock('../src/libs/axiosInstance', () => ({
    default: { get: vi.fn() },
    getOrCreateInstanceId: () => 'test-instance',
}));

const mockedGet = vi.mocked(axiosInstance.get);

const bundle = (id: string): GraphBundle => ({ graphs: [{ id, nodes: [] }] });
const mlirKey = (fileName: string) => [MLIR_QUERY_KEY, fileName];

afterEach(() => {
    vi.useRealTimers();
    vi.clearAllMocks();
});

describe('useMlir', () => {
    // A graph bundle can be large, so a file switched away from must not stay
    // cached for React Query's 5-minute default. #1745
    it('releases a file switched away from once a whole report would be released', async () => {
        const client = new QueryClient();
        applyReportQueryLifetimes(client);
        const wrapper = ({ children }: { children: React.ReactNode }) => (
            <QueryClientProvider client={client}>{children}</QueryClientProvider>
        );
        mockedGet.mockResolvedValueOnce({ data: bundle('a') }).mockResolvedValueOnce({ data: bundle('b') });

        const { result, rerender } = renderHook(({ fileName }) => useMlir(fileName), {
            wrapper,
            initialProps: { fileName: 'a.mlir' },
        });
        await waitFor(() => expect(result.current.data).toEqual(bundle('a')));

        // Fake timers from the switch on, so the release clock starts at zero.
        vi.useFakeTimers();
        rerender({ fileName: 'b.mlir' });

        await vi.advanceTimersByTimeAsync(WHOLE_REPORT_GC_TIME_MS - 1);
        expect(result.current.data).toEqual(bundle('b'));
        expect(client.getQueryData(mlirKey('a.mlir'))).toEqual(bundle('a'));

        await vi.advanceTimersByTimeAsync(1);
        expect(client.getQueryCache().find({ queryKey: mlirKey('a.mlir') })).toBeUndefined();
        expect(client.getQueryData(mlirKey('b.mlir'))).toEqual(bundle('b'));
    });
});
