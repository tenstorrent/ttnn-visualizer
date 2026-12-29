// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { AllocationKind } from '../src/definitions/AllocationSizes';
import getRunAllocations from '../src/functions/getRunAllocations';
import { useBuffers, useCircularBufferAllocations, useOperationRecords } from '../src/hooks/useAPI';
import { useAllocationSizes } from '../src/hooks/useAllocationSizes';
import { BuffersByOperation } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';

vi.mock('../src/hooks/useAPI', () => ({
    useBuffers: vi.fn(),
    useCircularBufferAllocations: vi.fn(),
    useOperationRecords: vi.fn(),
}));

interface QueryState {
    data?: unknown;
    isLoading?: boolean;
    error?: unknown;
}

const snapshot = (bufferType: BufferType, buffers: [address: number, size: number, deviceId: number][]) => [
    {
        id: 1,
        name: 'ttnn.op',
        buffers: buffers.map(([address, size, deviceId]) => ({
            address,
            size,
            device_id: deviceId,
            buffer_type: bufferType,
        })),
    },
];

// Built fresh per call, so the count one test caches can't answer for another.
const makeBuffersByType = (): Partial<Record<BufferType, BuffersByOperation[]>> => ({
    [BufferType.L1]: snapshot(BufferType.L1, [
        [100, 2048, 0],
        [100, 4096, 1],
    ]),
    [BufferType.L1_SMALL]: snapshot(BufferType.L1_SMALL, [[200, 16, 0]]),
    [BufferType.DRAM]: snapshot(BufferType.DRAM, [[300, 4096, 0]]),
});

const makeOperations = () => [
    {
        id: 1,
        name: 'ttnn.op',
        inputs: [],
        outputs: [
            { id: 7, address: 100, buffer_type: BufferType.L1 },
            { id: 8, address: 300, buffer_type: BufferType.DRAM },
        ],
    },
];

const makeCircularBuffers = () => [{ operation_id: 1, address: 400, size: 64 }];

/** Mocks the five queries, and returns the data it served so a test can serve it again. */
const mockQueries = (
    overridesByType: Partial<Record<BufferType, QueryState>> = {},
    operations: QueryState = {},
    circularBuffers: QueryState = {},
) => {
    const buffersByType = makeBuffersByType();
    const defaultOperations = makeOperations();
    const defaultCircularBuffers = makeCircularBuffers();

    vi.mocked(useBuffers).mockImplementation(
        (bufferType) =>
            ({
                data: buffersByType[bufferType as BufferType],
                isLoading: false,
                error: null,
                ...overridesByType[bufferType as BufferType],
            }) as never,
    );
    vi.mocked(useOperationRecords).mockReturnValue({
        data: defaultOperations,
        isLoading: false,
        error: null,
        ...operations,
    } as never);
    vi.mocked(useCircularBufferAllocations).mockReturnValue({
        data: defaultCircularBuffers,
        isLoading: false,
        error: null,
        ...circularBuffers,
    } as never);

    return { operations: defaultOperations, buffersByType, circularBuffers: defaultCircularBuffers };
};

describe('useAllocationSizes', () => {
    beforeEach(() => vi.clearAllMocks());
    afterEach(() => getRunAllocations.reset());

    it('reads each buffer type into its own kind, merges devices and adds the circular buffers', () => {
        mockQueries();

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current.allocations?.map(({ kind, size, tensorId }) => [kind, size, tensorId])).toEqual([
            [AllocationKind.L1, 4096, 7],
            [AllocationKind.L1_SMALL, 16, null],
            [AllocationKind.DRAM, 4096, 8],
            [AllocationKind.CIRCULAR_BUFFER, 64, null],
        ]);
        expect(result.current.allocations?.at(-1)).toEqual({
            kind: AllocationKind.CIRCULAR_BUFFER,
            address: 400,
            size: 64,
            firstOperationId: 1,
            lastOperationId: 1,
            tensorId: null,
        });
        expect(useBuffers).toHaveBeenCalledWith(BufferType.L1, false);
        expect(useBuffers).toHaveBeenCalledWith(BufferType.L1_SMALL, false);
        expect(useBuffers).toHaveBeenCalledWith(BufferType.DRAM, false);
    });

    it('keeps the count when the tab mounts again over the same query data', () => {
        mockQueries();

        const first = renderHook(() => useAllocationSizes()).result.current.allocations;
        const second = renderHook(() => useAllocationSizes()).result.current.allocations;

        expect(second).toBe(first);
    });

    it('counts again when only the L1 query brings new data', () => {
        const { operations, buffersByType, circularBuffers } = mockQueries();
        const { result, rerender } = renderHook(() => useAllocationSizes());
        const before = result.current.allocations;
        const sizesOf = (kind: AllocationKind) =>
            result.current.allocations?.filter((allocation) => allocation.kind === kind).map(({ size }) => size);

        mockQueries(
            {
                [BufferType.L1]: { data: snapshot(BufferType.L1, [[100, 8192, 0]]) },
                [BufferType.L1_SMALL]: { data: buffersByType[BufferType.L1_SMALL] },
                [BufferType.DRAM]: { data: buffersByType[BufferType.DRAM] },
            },
            { data: operations },
            { data: circularBuffers },
        );
        rerender();

        expect(result.current.allocations).not.toBe(before);
        expect(sizesOf(AllocationKind.L1)).toEqual([8192]);
        expect(sizesOf(AllocationKind.L1_SMALL)).toEqual([16]);
        expect(sizesOf(AllocationKind.DRAM)).toEqual([4096]);
    });

    it('takes the tensor from the operation a buffer first appears at', () => {
        const operations = [
            { id: 1, name: 'ttnn.op', inputs: [], outputs: [] },
            {
                id: 2,
                name: 'ttnn.op',
                inputs: [],
                outputs: [{ id: 12, address: 500, buffer_type: BufferType.L1 }],
            },
        ];
        const l1 = [
            { id: 1, name: 'ttnn.op', buffers: [{ address: 100, size: 64, device_id: 0, buffer_type: BufferType.L1 }] },
            {
                id: 2,
                name: 'ttnn.op',
                buffers: [{ address: 500, size: 2048, device_id: 0, buffer_type: BufferType.L1 }],
            },
        ];

        mockQueries(
            { [BufferType.L1]: { data: l1 }, [BufferType.L1_SMALL]: { data: [] }, [BufferType.DRAM]: { data: [] } },
            {
                data: operations,
            },
        );

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current.allocations?.find(({ address }) => address === 500)).toMatchObject({
            firstOperationId: 2,
            tensorId: 12,
        });
    });

    it('reports the error when any one query fails', () => {
        const error = new Error('Invalid response');

        mockQueries({ [BufferType.DRAM]: { data: undefined, error } });

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current).toEqual({ allocations: null, isLoading: false, error });
    });

    it('counts nothing until every query has settled', () => {
        mockQueries({}, { data: undefined, isLoading: true });

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current).toEqual({ allocations: null, isLoading: true, error: null });
    });

    it('waits for the circular buffers too', () => {
        mockQueries({}, {}, { data: undefined, isLoading: true });

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current).toEqual({ allocations: null, isLoading: true, error: null });
    });

    it('reports a failed circular buffer read', () => {
        const error = new Error('graph too large');

        mockQueries({}, {}, { data: undefined, error });

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current).toEqual({ allocations: null, isLoading: false, error });
    });
});
