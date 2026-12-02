// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { AllocationKind } from '../src/definitions/AllocationSizes';
import { useBuffers, useOperationsList } from '../src/hooks/useAPI';
import { useAllocationSizes } from '../src/hooks/useAllocationSizes';
import { BuffersByOperation, NodeType } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';

vi.mock('../src/hooks/useAPI', () => ({ useBuffers: vi.fn(), useOperationsList: vi.fn() }));

interface QueryState {
    data?: unknown;
    isLoading?: boolean;
    isError?: boolean;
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

const BUFFERS_BY_TYPE: Partial<Record<BufferType, BuffersByOperation[]>> = {
    [BufferType.L1]: snapshot(BufferType.L1, [
        [100, 2048, 0],
        [100, 2048, 1],
    ]),
    [BufferType.L1_SMALL]: snapshot(BufferType.L1_SMALL, [[200, 16, 0]]),
    [BufferType.DRAM]: snapshot(BufferType.DRAM, [[300, 4096, 0]]),
};

const OPERATIONS = [
    {
        id: 1,
        name: 'ttnn.op',
        inputs: [],
        outputs: [],
        device_operations: [
            { node_type: NodeType.circular_buffer_allocate, id: 5, params: { address: '400', size: '64' } },
        ],
    },
];

const mockQueries = (overridesByType: Partial<Record<BufferType, QueryState>> = {}, operations: QueryState = {}) => {
    vi.mocked(useBuffers).mockImplementation(
        (bufferType) =>
            ({
                data: BUFFERS_BY_TYPE[bufferType as BufferType],
                isLoading: false,
                isError: false,
                ...overridesByType[bufferType as BufferType],
            }) as never,
    );
    vi.mocked(useOperationsList).mockReturnValue({
        data: OPERATIONS,
        isLoading: false,
        isError: false,
        ...operations,
    } as never);
};

describe('useAllocationSizes', () => {
    beforeEach(() => vi.clearAllMocks());

    it('reads each buffer type into its own kind, merges devices and adds the circular buffers', () => {
        mockQueries();

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current.allocations?.map(({ kind, size }) => [kind, size])).toEqual([
            [AllocationKind.L1, 2048],
            [AllocationKind.L1_SMALL, 16],
            [AllocationKind.DRAM, 4096],
            [AllocationKind.CIRCULAR_BUFFER, 64],
        ]);
        expect(useBuffers).toHaveBeenCalledWith(BufferType.L1, false);
        expect(useBuffers).toHaveBeenCalledWith(BufferType.L1_SMALL, false);
        expect(useBuffers).toHaveBeenCalledWith(BufferType.DRAM, false);
    });

    it('reports an error when any one query fails', () => {
        mockQueries({ [BufferType.DRAM]: { data: undefined, isError: true } });

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current).toEqual({ allocations: null, isLoading: false, isError: true });
    });

    it('counts nothing until every query has settled', () => {
        mockQueries({}, { data: undefined, isLoading: true });

        const { result } = renderHook(() => useAllocationSizes());

        expect(result.current).toEqual({ allocations: null, isLoading: true, isError: false });
    });
});
