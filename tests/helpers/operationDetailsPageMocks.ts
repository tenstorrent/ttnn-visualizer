// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Node, NodeType } from '../../src/model/APIData';
import { ReportLinkMatchResult } from '../../src/definitions/ReportLinks';
import type { DeviceOperationPerf } from '../../src/hooks/useDeviceOperationPerf';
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

// The linked performance report never arrives, so no perf renders.
export const PERF_PENDING: DeviceOperationPerf = {
    linkStatus: ReportLinkMatchResult.PENDING,
    hasPerformanceReport: false,
    rowByStartNodeId: new Map(),
    totalDeviceTimeUs: 0,
    hasHardwareCounters: false,
    isMultiDeviceReport: false,
};

// The Buffers column of each buffer row's running totals, which read CBs, Buffers, Total.
export const getRunningBufferTotals = (container: Element) =>
    [...container.querySelectorAll('.device-operation .title .memory-info')].map(
        (info) => info.children[1].textContent,
    );

// Each legend row's core count, as `x N cores`.
export const getLegendMultipliers = (container: Element) =>
    [...container.querySelectorAll('.memory-legend-row .legend-multipliers')].map((row) => row.textContent);

export const deviceOperation = {
    id: 0,
    node_type: NodeType.function_start,
    params: { name: 'Conv2dDeviceOperation' },
    connections: [],
    inputs: [],
    outputs: [],
    stacking_level: 0,
} as unknown as Node;
