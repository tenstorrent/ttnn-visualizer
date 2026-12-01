// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { Suspense } from 'react';
import { Classes } from '@blueprintjs/core';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import OperationDetailsComponent from '../src/components/operation-details/OperationDetailsComponent';
import FullHeightLoader from '../src/components/FullHeightLoader';
import { TEST_IDS } from '../src/definitions/TestIds';
import { Node, NodeType } from '../src/model/APIData';
import { TestProviders } from './helpers/TestProviders';
import { buildOperationDetailsData } from './helpers/operationDetailsFixtures';

const apiMock = vi.hoisted(() => ({ deviceOperations: [] as Node[] }));

// Holds the dialog's chunk "in flight" until the case releases it, and records that it was asked for.
const graphChunk = vi.hoisted(() => {
    let release = () => {};
    const loaded = new Promise<void>((resolve) => {
        release = resolve;
    });

    return { requested: false, loaded, release: () => release() };
});

vi.mock('../src/hooks/useAPI', () => ({
    useOperationsList: () => ({ data: [{ id: 0 }, { id: 1 }].map((op) => ({ ...op, name: 'op' })) }),
    useGetL1StartMarker: () => 0,
    useGetL1SmallMarker: () => 1_500_000,
    useTensors: () => ({ data: [] }),
    useOperationDetails: (operationId: number) => ({
        operationDetails: {
            data: buildOperationDetailsData({
                id: operationId,
                name: 'ttnn.conv2d',
                device_operations: apiMock.deviceOperations,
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
}));

// The dialog's module resolves only when the case releases it, as a slow chunk would.
vi.mock('../src/components/operation-details/DeviceOperationsGraphComponent', async () => {
    graphChunk.requested = true;
    await graphChunk.loaded;

    return { default: () => <div role='dialog'>Device operations graph</div> };
});

// Everything else on the page has its own spec; only the dialog's loading matters here.
vi.mock('../src/components/operation-details/L1Plots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/DRAMPlots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/MemoryPlotRenderer', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/StackTrace', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/DeviceOperationsFullRender', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/TensorDetailsList', () => ({ default: () => null }));
vi.mock('../src/components/OperationArguments', () => ({ default: () => null }));
vi.mock('../src/components/OperationDetailsNavigation', () => ({ default: () => null }));

const deviceOperation = {
    id: 0,
    node_type: NodeType.function_start,
    params: { name: 'Conv2dDeviceOperation' },
    connections: [],
    inputs: [],
    outputs: [],
    stacking_level: 0,
} as unknown as Node;

// The page's own boundary stands in for Layout's, so a suspension that escaped the dialog's would show.
const renderOperation = () =>
    render(
        <TestProviders>
            <Suspense
                fallback={
                    <FullHeightLoader
                        label='Loading page'
                        testId={TEST_IDS.ROUTE_LOADING_FALLBACK}
                    />
                }
            >
                <OperationDetailsComponent operationId={1} />
            </Suspense>
        </TestProviders>,
    );

afterEach(() => {
    cleanup();
    apiMock.deviceOperations = [];
});

describe('OperationDetailsComponent device operations graph', () => {
    it('loads the graph on demand, keeping the page up while it loads', async () => {
        apiMock.deviceOperations = [deviceOperation];
        renderOperation();
        const button = screen.getByRole('button', { name: /device operations graph view/i });

        expect(graphChunk.requested).toBe(false);
        fireEvent.mouseEnter(button);
        await waitFor(() => expect(graphChunk.requested).toBe(true));

        expect(button).not.toHaveClass(Classes.LOADING);
        fireEvent.click(button);
        // Says it is working while the chunk loads, rather than leaving a dead button
        expect(button).toHaveClass(Classes.LOADING);
        expect(screen.getByRole('heading', { name: 'Device operations' })).toBeInTheDocument();
        expect(screen.queryByTestId(TEST_IDS.ROUTE_LOADING_FALLBACK)).toBeNull();
        expect(screen.queryByRole('dialog')).toBeNull();

        graphChunk.release();
        await act(() => graphChunk.loaded);

        expect(await screen.findByRole('dialog')).toHaveTextContent('Device operations graph');
        expect(button).not.toHaveClass(Classes.LOADING);
        expect(screen.getByRole('heading', { name: 'Device operations' })).toBeInTheDocument();
    });

    it('offers no graph, and prints no stray count, for an operation without device operations', () => {
        renderOperation();

        expect(screen.queryByRole('button', { name: /device operations graph view/i })).toBeNull();
        // `length && …` rendered the 0 itself as a text node beside the heading
        const heading = screen.getByRole('heading', { name: 'Device operations' });
        const strayText = Array.from(heading.parentElement?.childNodes ?? [])
            .filter((child) => child.nodeType === window.Node.TEXT_NODE)
            .map((child) => child.textContent);
        expect(strayText).not.toContain('0');
    });
});
