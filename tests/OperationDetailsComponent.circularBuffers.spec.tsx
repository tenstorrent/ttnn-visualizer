// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { Node, NodeType, OperationError } from '../src/model/APIData';
import { buildOperationDetailsData, createNodeFactory } from './helpers/operationDetailsFixtures';
import { renderOperationDetailsPage } from './helpers/renderOperationDetailsPage';

const apiMock = vi.hoisted(() => ({
    deviceOperations: [] as Node[],
    error: null as OperationError | null,
}));

vi.mock('../src/hooks/useAPI', async () => ({
    ...(await import('./helpers/operationDetailsPageMocks')).useAPIMock,
    useOperationDetails: (operationId: number) => ({
        operationDetails: {
            data: buildOperationDetailsData({
                id: operationId,
                device_operations: apiMock.deviceOperations,
                error: apiMock.error,
            }),
            isLoading: false,
            status: 'success',
        },
    }),
}));

// Everything else on the page has its own spec; only the switch matters here.
vi.mock('../src/components/operation-details/L1Plots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/DRAMPlots', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/MemoryPlotRenderer', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/StackTrace', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/DeviceOperationsGraphComponent', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/DeviceOperationsFullRender', () => ({ default: () => null }));
vi.mock('../src/components/operation-details/TensorDetailsList', () => ({ default: () => null }));
vi.mock('../src/components/OperationArguments', () => ({ default: () => null }));
vi.mock('../src/components/OperationDetailsNavigation', () => ({ default: () => null }));

const mkNode = createNodeFactory();
const buildNode = (nodeType: NodeType, params: object = {}): Node =>
    mkNode({ node_type: nodeType, params } as unknown as Partial<Node>);

const buildLaunch = (name: string, params: object, ...inner: Node[]): Node[] => [
    buildNode(NodeType.function_start, { name, ...params }),
    buildNode(NodeType.circular_buffer_deallocate_all),
    ...inner,
    buildNode(NodeType.function_end, { name }),
];

const buildCircularBuffer = (): Node =>
    buildNode(NodeType.circular_buffer_allocate, {
        address: 99104,
        size: 64,
        core_range_set: '{[0-0 - 7-7]}',
        globally_allocated: '0',
    });

const getSwitch = () => screen.getByRole('checkbox', { name: 'Show Circular Buffers Details' });

afterEach(() => {
    cleanup();
    apiMock.deviceOperations = [];
    apiMock.error = null;
});

describe('OperationDetailsComponent circular buffers switch (#1120)', () => {
    // The page draws from a copy without the free-all, an older report's only sign of a launch.
    it('says why the switch is off from the graph as captured', () => {
        apiMock.deviceOperations = buildLaunch('Untilize', {});
        renderOperationDetailsPage();

        expect(getSwitch()).toBeDisabled();
        expect(getSwitch()).toHaveAccessibleDescription(
            'tt-metal recorded no circular buffers for this operation, most likely because it ran from the program cache.',
        );
    });

    // Older tt-metal versions leave a failed launch's scope open, so only the operation's error shows it failed.
    it('says the launch failed when the operation has an error', () => {
        apiMock.deviceOperations = buildLaunch('Untilize', {}).slice(0, -1);
        apiMock.error = {
            error_type: 'RuntimeError',
            error_message: 'Shape mismatch',
            stack_trace: '',
            timestamp: '',
            rank: 0,
        };
        renderOperationDetailsPage();

        expect(getSwitch()).toBeDisabled();
        expect(getSwitch()).toHaveAccessibleDescription(
            "This operation's launch failed, and tt-metal recorded no circular buffers for it.",
        );
    });

    it('keeps the page up when the stored graph is not an array', () => {
        apiMock.deviceOperations = 'captured graph unavailable' as unknown as Node[];
        renderOperationDetailsPage();

        expect(getSwitch()).toBeDisabled();
        expect(getSwitch()).toHaveAccessibleDescription(
            'This report has no captured graph for this operation, so its use of circular buffers is unknown.',
        );
    });

    it('leaves the switch on, and says how much it covers, when one launch recorded none', () => {
        apiMock.deviceOperations = [
            ...buildLaunch('HaloDeviceOperation', { program_cache_hit: false }, buildCircularBuffer()),
            ...buildLaunch('Conv2dDeviceOperation', { program_cache_hit: true }),
        ];
        renderOperationDetailsPage();

        expect(getSwitch()).toBeEnabled();
        expect(getSwitch()).toHaveAccessibleDescription(
            "tt-metal recorded circular buffers for only 1 of this operation's 2 device operations.",
        );
    });

    it('leaves a working switch with no note when every launch recorded its own', () => {
        apiMock.deviceOperations = buildLaunch(
            'HaloDeviceOperation',
            { program_cache_hit: false },
            buildCircularBuffer(),
        );
        renderOperationDetailsPage();

        expect(getSwitch()).toBeEnabled();
        expect(getSwitch()).not.toHaveAccessibleDescription();

        fireEvent.click(getSwitch());

        expect(getSwitch()).toBeChecked();

        fireEvent.click(getSwitch());

        expect(getSwitch()).not.toBeChecked();
    });
});
