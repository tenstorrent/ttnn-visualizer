// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Node, NodeType } from '../src/model/APIData';
import { OperationDetails } from '../src/model/OperationDetails';
import { L1_DEFAULT_BANK_COUNT } from '../src/definitions/L1MemorySize';
import { ReportLinkMatchResult } from '../src/definitions/ReportLinks';
import { FIXTURE_INTERLEAVED_L1_PARAMS, FIXTURE_L1_BANK_COUNT } from './helpers/operationDetailsFixtures';
import { deviceOperation, operationDetailsApi } from './helpers/operationDetailsPageMocks';
import { renderOperationDetailsPage } from './helpers/renderOperationDetailsPage';

const l1PlotsProps = vi.hoisted(() => ({ previousOperationDetails: null as OperationDetails | null }));
// What useGetL1BankCount gives: the devices' bank count, or null until they load.
const devices = vi.hoisted(() => ({ l1BankCount: null as number | null }));
// Handed back unchanged on every render, as react-query does, so a later memo on this data can't hide a stale count.
const operationDetailsById = vi.hoisted(() => new Map<number, unknown>());

vi.mock('../src/hooks/useAPI', async () => {
    const { useAPIMock } = await import('./helpers/operationDetailsPageMocks');
    const useOperationDetails = (operationId: number) => {
        if (!operationDetailsById.has(operationId)) {
            operationDetailsById.set(operationId, useAPIMock.useOperationDetails(operationId));
        }

        return operationDetailsById.get(operationId);
    };

    return {
        ...useAPIMock,
        useGetL1BankCount: () => devices.l1BankCount,
        useOperationDetails,
        // The previous operation runs the same graph, so its details hold the same buffer.
        usePreviousOperationDetails: (operationId: number) => useOperationDetails(operationId - 1),
        // Device operations' own hooks.
        useDevices: () => ({ data: [{ num_x_cores: 2, num_y_cores: 2, worker_l1_size: 1_500_000 }] }),
        useOperationHardwareCounters: () => ({ data: undefined, error: null, isLoading: true }),
    };
});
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

// The previous operation's details reach only the plots.
vi.mock('../src/components/operation-details/L1Plots', () => ({
    default: ({ previousOperationDetails }: { previousOperationDetails: OperationDetails }) => {
        l1PlotsProps.previousOperationDetails = previousOperationDetails;

        return null;
    },
}));
// Everything else on the page has its own spec.
vi.mock('../src/components/operation-details/DRAMPlots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/MemoryPlotRenderer', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/StackTrace', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/TensorDetailsList', () => ({ default: () => null }));
vi.mock('../src/components/OperationArguments', () => ({ default: () => null }));
vi.mock('../src/components/OperationDetailsNavigation', () => ({ default: () => null }));

const interleavedBuffer = {
    id: 1,
    node_type: NodeType.buffer_allocate,
    params: { address: '900', ...FIXTURE_INTERLEAVED_L1_PARAMS },
    connections: [],
    inputs: [],
    outputs: [],
} as unknown as Node;

beforeEach(() => {
    devices.l1BankCount = FIXTURE_L1_BANK_COUNT;
});

afterEach(() => {
    cleanup();
    operationDetailsApi.deviceOperations = [];
    operationDetailsById.clear();
    l1PlotsProps.previousOperationDetails = null;
});

describe('OperationDetailsComponent L1 bank count', () => {
    it("draws an interleaved L1 buffer and the peak over the bank count of the report's devices", () => {
        operationDetailsApi.deviceOperations = [deviceOperation, interleavedBuffer];
        const { container } = renderOperationDetailsPage();

        const row = container.querySelector('.device-operations-full-render .memory-legend-row');
        expect(row?.querySelector('.nowrap')).toHaveTextContent('1 KiB');
        expect(screen.getByText(`x ${FIXTURE_L1_BANK_COUNT} cores`)).toBeInTheDocument();
        expect(
            container.querySelector('.device-operations-full-render-wrap .peak-load .format-numbers'),
        ).toHaveTextContent('1 KiB');
    });

    it("splits the previous operation's interleaved L1 buffer over the same bank count", () => {
        operationDetailsApi.deviceOperations = [deviceOperation, interleavedBuffer];
        renderOperationDetailsPage();

        expect(l1PlotsProps.previousOperationDetails?.l1BufferFootprintByNodeId.get(interleavedBuffer.id)).toEqual({
            perCoreSize: 1024,
            numCores: FIXTURE_L1_BANK_COUNT,
        });
    });

    it('redraws an interleaved L1 buffer over the bank count once the devices load', () => {
        devices.l1BankCount = null;
        operationDetailsApi.deviceOperations = [deviceOperation, interleavedBuffer];
        const { container, rerenderPage } = renderOperationDetailsPage();

        expect(screen.getByText(`x ${L1_DEFAULT_BANK_COUNT} cores`)).toBeInTheDocument();

        devices.l1BankCount = FIXTURE_L1_BANK_COUNT;
        rerenderPage();

        expect(screen.getByText(`x ${FIXTURE_L1_BANK_COUNT} cores`)).toBeInTheDocument();
        expect(screen.queryByText(`x ${L1_DEFAULT_BANK_COUNT} cores`)).not.toBeInTheDocument();
        expect(
            container.querySelector('.device-operations-full-render-wrap .peak-load .format-numbers'),
        ).toHaveTextContent('1 KiB');
    });
});
