// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Node, NodeType } from '../src/model/APIData';
import { ReportLinkMatchResult } from '../src/definitions/ReportLinks';
import { deviceOperation, operationDetailsApi } from './helpers/operationDetailsPageMocks';
import { renderOperationDetailsPage } from './helpers/renderOperationDetailsPage';

// A Blackhole demo device's L1 bank count, which the fallback of 64 can't be mistaken for.
const L1_BANK_COUNT = 110;

vi.mock('../src/hooks/useAPI', async () => ({
    ...(await import('./helpers/operationDetailsPageMocks')).useAPIMock,
    useGetL1BankCount: () => L1_BANK_COUNT,
    // Device operations' own hooks.
    useDevices: () => ({ data: [{ num_x_cores: 2, num_y_cores: 2, worker_l1_size: 1_500_000 }] }),
    useOperationHardwareCounters: () => ({ data: undefined, error: null, isLoading: true }),
}));
vi.mock('../src/hooks/useDeviceOperationPerf', () => ({
    useDeviceOperationPerf: () => ({
        linkStatus: ReportLinkMatchResult.PENDING,
        hasPerformanceReport: false,
        rowByStartNodeId: new Map(),
        totalDeviceTimeUs: 0,
        hasHardwareCounters: false,
        isMultiDeviceReport: false,
    }),
}));

// Everything else on the page has its own spec.
vi.mock('../src/components/operation-details/L1Plots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/DRAMPlots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/MemoryPlotRenderer', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/StackTrace', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/TensorDetailsList', () => ({ default: () => null }));
vi.mock('../src/components/OperationArguments', () => ({ default: () => null }));
vi.mock('../src/components/OperationDetailsNavigation', () => ({ default: () => null }));

afterEach(() => {
    cleanup();
    operationDetailsApi.deviceOperations = [];
});

describe('OperationDetailsComponent L1 bank count', () => {
    it("draws an interleaved L1 buffer split over the bank count of the report's devices", () => {
        operationDetailsApi.deviceOperations = [
            deviceOperation,
            {
                id: 1,
                node_type: NodeType.buffer_allocate,
                // 110 KiB with no recorded size: 1 KiB on each bank.
                params: { address: '900', type: 'L1', size: String(1024 * L1_BANK_COUNT), num_cores: '0' },
                connections: [],
                inputs: [],
                outputs: [],
            } as unknown as Node,
        ];
        const { container } = renderOperationDetailsPage();

        const row = container.querySelector('.device-operations-full-render .memory-legend-row');
        expect(row?.querySelector('.nowrap')).toHaveTextContent('1 KiB');
        expect(screen.getByText(`x ${L1_BANK_COUNT} cores`)).toBeInTheDocument();
    });
});
