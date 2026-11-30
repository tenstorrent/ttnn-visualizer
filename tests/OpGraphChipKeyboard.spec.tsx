// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { MemoryRouter } from 'react-router';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react';
import { type NodeChange, ReactFlow, ReactFlowProvider } from '@xyflow/react';

import OpGraphBlockNode from '../src/components/operation-graph/OpGraphBlockNode';
import OpGraphNode from '../src/components/operation-graph/OpGraphNode';
import OperationGraphReactFlow from '../src/components/operation-graph/OperationGraphReactFlow';
import { buildOpGraph } from '../src/components/operation-graph/opGraphBuilder';
import {
    type OpGraphBuildOptions,
    type OpGraphBuiltGraph,
    type OpGraphFlowNode,
    OpGraphNodeType,
    type OpGraphSourceOperation,
} from '../src/components/operation-graph/opGraphTypes';
import { ResizeObserverStub } from './helpers/clusterTopologyFixtures';
import { operation, pressEnterOn, withDeviceOperations } from './helpers/opGraphFixtures';

// Only the layout worker is stubbed: builds run synchronously when a test delivers them.
const worker = vi.hoisted(() => ({
    operations: [] as OpGraphSourceOperation[],
    onBuilt: null as ((graph: OpGraphBuiltGraph) => void) | null,
    requested: null as OpGraphBuildOptions | null,
    runBuild: (options: OpGraphBuildOptions) => {
        worker.requested = options;
    },
}));

vi.mock('../src/components/operation-graph/useOpGraphLayoutWorker', () => ({
    useOpGraphLayoutWorker: (operations: OpGraphSourceOperation[], onBuilt: (graph: OpGraphBuiltGraph) => void) => {
        worker.operations = operations;
        worker.onBuilt = onBuilt;
        return { runBuild: worker.runBuild, isBuilding: false };
    },
}));

// The real React Flow, since the selection under test is its own node `onKeyDown`.
const NODE_TYPES = {
    [OpGraphNodeType.OP]: OpGraphNode,
    [OpGraphNodeType.BLOCK]: OpGraphBlockNode,
};

const OPERATION_NODE: OpGraphFlowNode = {
    id: '14',
    type: OpGraphNodeType.OP,
    position: { x: 0, y: 0 },
    width: 160,
    height: 60,
    data: {
        operationId: 14,
        label: 'ttnn.linear',
        fileIdentifier: '',
        filterString: '',
        deviceOperationCount: 7,
    },
};

const BLOCK_NODE: OpGraphFlowNode = {
    id: 'block:12',
    type: OpGraphNodeType.BLOCK,
    position: { x: 0, y: 0 },
    width: 160,
    height: 60,
    data: {
        operationId: 12,
        label: 'layer_a → layer_b',
        fileIdentifier: '',
        filterString: '',
        deviceOperationCount: 0,
        blockInstanceId: 'block:12',
        opCount: 4,
        metaLine: '4 ops',
    },
};

const CHIPS = [
    { kind: 'device-operation', node: OPERATION_NODE, name: 'Show 7 device operations' },
    { kind: 'folded block', node: BLOCK_NODE, name: 'Expand 4 operations' },
];

const renderFlow = (node: OpGraphFlowNode, selected = false) => {
    const onNodesChange = vi.fn<(changes: NodeChange<OpGraphFlowNode>[]) => void>();
    render(
        <ReactFlowProvider>
            <ReactFlow
                nodes={[{ ...node, selected }]}
                nodeTypes={NODE_TYPES}
                onNodesChange={onNodesChange}
            />
        </ReactFlowProvider>,
    );
    return onNodesChange;
};

const selectChanges = (onNodesChange: ReturnType<typeof renderFlow>) =>
    onNodesChange.mock.calls.flatMap(([changes]) => changes).filter((change) => change.type === 'select');

const flowNode = (id: string) => document.querySelector<HTMLElement>(`.react-flow__node[data-id="${id}"]`)!;

// jsdom has no ResizeObserver, and React Flow measures its pane and every node with one.
beforeAll(() => {
    vi.stubGlobal('ResizeObserver', ResizeObserverStub);
    // jsdom has no DOMMatrixReadOnly either; React Flow reads the zoom off it when it measures a node.
    vi.stubGlobal(
        'DOMMatrixReadOnly',
        class {
            m22 = 1;
        },
    );
});

afterAll(() => {
    vi.unstubAllGlobals();
});

afterEach(cleanup);

describe('graph chip keyboard', () => {
    describe.each(CHIPS)('$kind chip', ({ node, name }) => {
        it.each([
            ['Enter', 'Enter'],
            ['Space', ' '],
        ])('does not select the operation on %s', (_label, key) => {
            const onNodesChange = renderFlow(node);
            const chip = screen.getByRole('button', { name });

            chip.focus();
            fireEvent.keyDown(chip, { key });

            expect(selectChanges(onNodesChange)).toEqual([]);
        });

        it('leaves Enter on the node itself selecting it', () => {
            const onNodesChange = renderFlow(node);

            fireEvent.keyDown(flowNode(node.id), { key: 'Enter' });

            expect(selectChanges(onNodesChange)).toEqual([{ type: 'select', id: node.id, selected: true }]);
        });

        it('leaves Escape on the chip clearing the selection', () => {
            const onNodesChange = renderFlow(node, true);

            fireEvent.keyDown(screen.getByRole('button', { name }), { key: 'Escape' });

            expect(selectChanges(onNodesChange)).toEqual([{ type: 'select', id: node.id, selected: false }]);
        });
    });
});

describe('graph chip keyboard, in the graph view', () => {
    const OPERATIONS = [
        operation(1, 'ttnn.to_layout', [2]),
        withDeviceOperations(operation(2, 'ttnn.linear', [3]), ['AlphaOperation', 'BetaOperation', 'GammaOperation']),
        operation(3, 'ttnn.relu', []),
    ];

    const deliverRequested = () => {
        act(() => {
            worker.onBuilt?.(buildOpGraph(worker.operations, worker.requested!));
        });
    };

    const nextFrame = () =>
        act(async () => {
            await new Promise((resolve) => {
                requestAnimationFrame(resolve);
            });
        });

    it('toggles the device operations both ways without selecting, focus following the chip', async () => {
        // React Flow renders a rebuilt node a pass after the view commits it, which the view spec's stub doesn't.
        render(
            <MemoryRouter>
                <OperationGraphReactFlow
                    operationList={OPERATIONS}
                    isPerfReportLoaded={false}
                />
            </MemoryRouter>,
        );
        deliverRequested();

        pressEnterOn(screen.getByRole('button', { name: 'Show 3 device operations' }));
        deliverRequested();
        await nextFrame();

        expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Hide device operations' }));
        expect(screen.queryByLabelText('Selected operation details')).toBeNull();

        pressEnterOn(screen.getByRole('button', { name: 'Hide device operations' }));
        deliverRequested();
        await nextFrame();

        expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Show 3 device operations' }));
        expect(screen.queryByLabelText('Selected operation details')).toBeNull();
    });
});
