// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Node, NodeType } from '../../src/model/APIData';
import { buildOperationDetailsData } from './operationDetailsFixtures';

// The useAPI hooks OperationDetailsComponent reads, for specs of its device operations graph. Wire it
// with `vi.mock('../src/hooks/useAPI', async () => (await import('./helpers/operationDetailsPageMocks')).useAPIMock)`.
// This module must not import the component: the mock factory loads it while useAPI is being mocked.
export const operationDetailsApi = { deviceOperations: [] as Node[] };

export const useAPIMock = {
    useOperationRecords: () => ({ data: [{ id: 0 }, { id: 1 }].map((op) => ({ ...op, name: 'op' })) }),
    useGetL1StartMarker: () => 0,
    useGetL1SmallMarker: () => 1_500_000,
    // What the hook gives before the devices load.
    useGetL1BankCount: () => null,
    useTensors: () => ({ data: [] }),
    useOperationDetails: (operationId: number) => ({
        operationDetails: {
            data: buildOperationDetailsData({
                id: operationId,
                name: 'ttnn.conv2d',
                device_operations: operationDetailsApi.deviceOperations,
            }),
            isLoading: false,
            status: 'success',
        },
    }),
    usePreviousOperationDetails: (operationId: number) => ({
        operationDetails: { data: buildOperationDetailsData({ id: operationId - 1 }), isLoading: false },
    }),
    useGetTensorDeallocationReportByOperation: () => ({
        lateDeallocationsByOperation: new Map(),
        nonDeallocatedTensorList: new Map(),
        status: 'success',
        operationRange: null,
    }),
};

export const deviceOperation = {
    id: 0,
    node_type: NodeType.function_start,
    params: { name: 'Conv2dDeviceOperation' },
    connections: [],
    inputs: [],
    outputs: [],
    stacking_level: 0,
} as unknown as Node;
