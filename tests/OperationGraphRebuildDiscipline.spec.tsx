// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import type { ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { getDefaultStore } from 'jotai';

import { IconNames } from '@blueprintjs/icons';
import type { NodeChange } from '@xyflow/react';

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import {
    type GraphFixtureOperation,
    blockButton,
    clickWithPointer,
    detailFor,
    deviceSubgraphOf,
    hideDeallocateSwitch,
    operation,
    pressEnterOn,
    pressEnterOnBlueprintButton,
    pressSpaceOn,
    renderedNode,
    seedOperationDetails,
    summariesFor,
    withDeviceOperations,
} from './helpers/opGraphFixtures';
import type {
    OpGraphBuildOptions,
    OpGraphBuiltGraph,
    OpGraphDeviceSubgraph,
    OpGraphFlowEdge,
    OpGraphFlowNode,
    OpGraphSourceOperation,
} from '../src/components/operation-graph/opGraphTypes';
import { OpGraphGrouping } from '../src/components/operation-graph/opGraphTypes';
import { OpGraphBlockAction } from '../src/definitions/OpGraphBlockAction';

// A layout is the most expensive thing this view can do, and every cheap
// interaction — typing, selecting, stepping matches — is one dependency array away
// from triggering one. Nothing else counts `runBuild`, so a plausible-looking
// tidy-up of that effect's deps would relayout per keystroke and still go green.
const runBuild = vi.fn();

// Populated on render by the stubs below. Renders accumulate so a test can compare
// what React Flow was handed before and after an interaction.
const flowRenders: { nodes: OpGraphFlowNode[]; edges: OpGraphFlowEdge[] }[] = [];
const harness: {
    onBuilt: ((graph: OpGraphBuiltGraph) => void) | null;
    setNodes: ((updater: (previous: OpGraphFlowNode[]) => OpGraphFlowNode[]) => void) | null;
    setEdges: ((updater: (previous: OpGraphFlowEdge[]) => OpGraphFlowEdge[]) => void) | null;
    onNodeClick: ((event: unknown, node: OpGraphFlowNode) => void) | null;
    onNodeDoubleClick: ((event: unknown, node: OpGraphFlowNode) => void) | null;
    onNodesChange: ((changes: NodeChange<OpGraphFlowNode>[]) => void) | null;
    // Left as `undefined` by the view when the overlay is off, which is the gating
    // a test can only see by reading the prop React Flow was actually handed.
    onNodeMouseEnter: ((event: unknown, node: OpGraphFlowNode) => void) | undefined;
    onNodeMouseLeave: (() => void) | undefined;
    onPaneClick: (() => void) | null;
    // What the view actually derived from `operationList`. Builds run against this
    // rather than a reimplementation, so a field the mapping stops carrying fails
    // here instead of silently changing what detection fingerprints on.
    sourceOperations: OpGraphSourceOperation[] | null;
    setIsBuilding: ((isBuilding: boolean) => void) | null;
} = {
    onBuilt: null,
    sourceOperations: null,
    setIsBuilding: null,
    setNodes: null,
    setEdges: null,
    onNodeClick: null,
    onNodeDoubleClick: null,
    onNodesChange: null,
    onNodeMouseEnter: undefined,
    onNodeMouseLeave: undefined,
    onPaneClick: null,
};

// What `useNodesState` hands the view as its change applier. Stable, because the
// view's own handler lists it as a dependency.
const applyNodeChanges = vi.fn();

// A real subscriber list. The zoom effect's entire contract is what it writes when
// the store publishes, so a `subscribe` that never invoked its callback left both
// the initial write and the subscription itself impossible to falsify.
const flowTransform: { current: [number, number, number] } = { current: [0, 0, 1] };

// Real spies rather than inert stubs: the viewport anchor is the mechanism this
// branch extends, and it was unobservable. `knownNodeIds` is populated by every
// delivered graph so `getNode` can tell a live id from a stale one. Hoisted
// because the `@xyflow/react` factory below is, and it reads them eagerly.
// What the stubbed store answers `getNode` with, at the origin. The movers read
// the store rather than the rendered array, so a test checking where a node was
// moved to has to measure against this and not against `lastFlowRender()`.
const STORE_NODE = { width: 100, height: 40 };

const { setCenter, setViewport, knownNodeIds, flowStoreLag, viewportState, absolutePositionById } = vi.hoisted(() => ({
    setCenter: vi.fn(() => Promise.resolve()),
    setViewport: vi.fn(() => Promise.resolve()),
    knownNodeIds: new Set<string>(),
    // Configurable, because a viewport pinned at the origin cannot tell "did not
    // need to move" apart from "moved wrongly against a stale read" — every graph
    // intersects the pane there. Twice now the interesting bug has been on the far
    // side of that line. `setViewport` deliberately does *not* write back to it:
    // the real one tweens, so an effect on the same commit reads the pre-tween
    // value, and that lag is the thing under test. #2008
    viewportState: { current: { x: 0, y: 0, zoom: 0.5 } },
    // React Flow's store trails `setNodes`, so a `getNode` in an effect that runs on
    // the same commit answers `undefined`. This harness repopulates `knownNodeIds`
    // during render, which hides that entirely — code reading `getNode` on entry was
    // green here and did nothing in the app. Set this to model the lag. #2007
    flowStoreLag: { isBlind: false },
    // A container child's `position` is an offset from its container and only the
    // store holds the resolved coordinate. With both frames at the origin no test
    // could tell a mover reading one from a mover reading the other, which is the
    // bug that threw the view across the graph on a fan member. Tests that care put
    // the node's absolute position here; the rest keep both at the origin. #2028
    absolutePositionById: new Map<string, { x: number; y: number }>(),
}));
const flowStoreListeners = new Set<(state: { transform: [number, number, number] }) => void>();

// Not 1: a pan writes the viewport's existing zoom back, so a mutant that overwrites
// the scale is only visible when the existing scale is distinctive. #2007
const PANNED_ZOOM = 0.5;
// jsdom measures every element as 0x0, which made `entryViewport` clamp to its floor in
// every test and the toolbar inset always 0 — so neither the fit nor the inset was
// under test. These are the shapes the real view has.
const PANE = { width: 1000, height: 800 };
const TOOLBAR_HEIGHT = 150;
// Within the column's `clamp(280px, 26%, 360px)`.
const SIDE_WIDTH = 300;
// The list alone sizes the column to its rows; a selection stretches it down the pane. #2087
const LIST_ONLY_SIDE_HEIGHT = 300;
const stubRect = (width: number, height: number, left = 0, top = 0) =>
    ({
        x: left,
        y: top,
        top,
        left,
        right: left + width,
        bottom: top + height,
        width,
        height,
        toJSON: () => ({}),
    }) as DOMRect;

// The view's chrome as measured with the pane `paneTop` px down the window. The column's heights stand in
// for `.op-graph-side` and `.op-graph-side-stretched` in `OperationGraphReactFlow.scss`, which jsdom can't lay out.
const measuredWithPaneAt = (paneTop: number) =>
    function measured(this: Element) {
        if (this.classList?.contains('op-graph-toolbar')) {
            return stubRect(PANE.width, TOOLBAR_HEIGHT, 0, paneTop);
        }
        if (this.classList?.contains(SIDE_CLASS)) {
            const height = this.classList.contains(SIDE_STRETCHED_CLASS) ? PANE.height : LIST_ONLY_SIDE_HEIGHT;
            return stubRect(SIDE_WIDTH, height, PANE.width - SIDE_WIDTH, paneTop);
        }
        return stubRect(PANE.width, PANE.height, 0, paneTop);
    };

vi.mock('@xyflow/react', async () => {
    const { useState, createElement, Fragment } = await import('react');
    const Passthrough = ({ children }: { children?: ReactNode }) => children ?? null;
    // Stable across renders: the real `useReactFlow` returns a stable API object,
    // and an unstable one here would invalidate the callbacks whose stability the
    // rebuild effect depends on, quietly weakening every assertion below.
    const flowApi = {
        setCenter,
        // `undefined` for an id the graph does not hold, which is the whole point
        // of the `nodeId ?? fallbackNodeId` fallback: the anchor id flips between a
        // block id and its first member id across a fold, and a getNode that
        // answered for any id at all made that fallback unfalsifiable.
        getNode: (id: string) =>
            !flowStoreLag.isBlind && knownNodeIds.has(id)
                ? { id, position: { x: 0, y: 0 }, width: STORE_NODE.width, height: STORE_NODE.height }
                : undefined,
        // The movers read this rather than `getNode`, because a node inside a
        // container positions itself against the container and only the store
        // holds the resolved coordinate. Same blindness gating, so the tests that
        // assert framing survives an empty store still mean it. #2028
        getInternalNode: (id: string) =>
            !flowStoreLag.isBlind && knownNodeIds.has(id)
                ? {
                      id,
                      position: { x: 0, y: 0 },
                      internals: { positionAbsolute: absolutePositionById.get(id) ?? { x: 0, y: 0 } },
                      width: STORE_NODE.width,
                      height: STORE_NODE.height,
                  }
                : undefined,
        getViewport: () => ({ ...viewportState.current }),
        setViewport,
    };
    // Stable like `flowApi`: the zoom effect lists the store as a dependency, so
    // a fresh object per render would resubscribe on every pass.
    const flowStoreApi = {
        getState: () => ({ transform: flowTransform.current }),
        subscribe: (listener: (state: { transform: [number, number, number] }) => void) => {
            flowStoreListeners.add(listener);
            return () => flowStoreListeners.delete(listener);
        },
    };
    return {
        ReactFlow: ({
            nodes,
            edges,
            nodeTypes,
            onNodeClick,
            onNodeDoubleClick,
            onNodesChange,
            onNodeMouseEnter,
            onNodeMouseLeave,
            onPaneClick,
            children,
        }: {
            nodes: OpGraphFlowNode[];
            edges: OpGraphFlowEdge[];
            nodeTypes?: Record<
                string,
                (props: { id: string; data: OpGraphFlowNode['data']; type?: string }) => ReactNode
            >;
            onNodeClick: (event: unknown, node: OpGraphFlowNode) => void;
            onNodeDoubleClick?: (event: unknown, node: OpGraphFlowNode) => void;
            onNodesChange: (changes: NodeChange<OpGraphFlowNode>[]) => void;
            onNodeMouseEnter?: (event: unknown, node: OpGraphFlowNode) => void;
            onNodeMouseLeave?: () => void;
            onPaneClick?: () => void;
            children?: ReactNode;
        }) => {
            flowRenders.push({ nodes, edges });
            harness.onNodeClick = onNodeClick;
            harness.onNodeDoubleClick = onNodeDoubleClick ?? null;
            harness.onNodesChange = onNodesChange;
            harness.onNodeMouseEnter = onNodeMouseEnter;
            harness.onNodeMouseLeave = onNodeMouseLeave;
            harness.onPaneClick = onPaneClick ?? null;
            return createElement(
                Fragment,
                null,
                nodes.map((node) => {
                    const NodeComponent = node.type === undefined ? undefined : nodeTypes?.[node.type];
                    // Wrapped as React Flow wraps it, focusable included, so a spec can scope a query to one node.
                    return NodeComponent === undefined
                        ? null
                        : createElement(
                              'div',
                              { key: node.id, className: 'react-flow__node', 'data-id': node.id, tabIndex: 0 },
                              createElement(NodeComponent, { id: node.id, data: node.data, type: node.type }),
                          );
                }),
                children ?? null,
            );
        },
        ReactFlowProvider: Passthrough,
        Background: () => null,
        Controls: () => null,
        Handle: () => null,
        MiniMap: () => null,
        Position: { Top: 'top', Bottom: 'bottom', Left: 'left', Right: 'right' },
        MarkerType: { ArrowClosed: 'arrowclosed' },
        ConnectionLineType: { SmoothStep: 'smoothstep' },
        useReactFlow: () => flowApi,
        useStoreApi: () => flowStoreApi,
        useNodesState: (initial: OpGraphFlowNode[]) => {
            const [value, setValue] = useState(initial);
            harness.setNodes = setValue;
            return [value, setValue, applyNodeChanges];
        },
        useEdgesState: (initial: OpGraphFlowEdge[]) => {
            const [value, setValue] = useState(initial);
            harness.setEdges = setValue;
            return [value, setValue, () => {}];
        },
        useStore: (selector: (state: { transform: [number, number, number] }) => unknown) =>
            selector({ transform: flowTransform.current }),
    };
});

// A failed detail is reported in a toast, which the expand tests below need not render. #2460
vi.mock('../src/functions/createToastNotification', () => ({
    default: vi.fn(),
    createToast: vi.fn(),
    dismissToast: vi.fn(),
}));

vi.mock('../src/components/operation-graph/useOpGraphLayoutWorker', async () => {
    const { useState } = await import('react');
    return {
        useOpGraphLayoutWorker: (operations: OpGraphSourceOperation[], onBuilt: (graph: OpGraphBuiltGraph) => void) => {
            // The real hook only reports a build once it has run past its spinner delay.
            const [isBuilding, setIsBuilding] = useState(false);
            harness.setIsBuilding = setIsBuilding;
            harness.sourceOperations = operations;
            harness.onBuilt = (graph) => {
                knownNodeIds.clear();
                for (const node of graph.nodes) {
                    knownNodeIds.add(node.id);
                }
                onBuilt(graph);
            };
            return { runBuild, isBuilding };
        },
    };
});

// Wraps the real traversal instead of replacing it: the rendering assertions need
// the true path, and one assertion needs to count how often it is computed.
vi.mock('../src/components/operation-graph/opGraphCriticalPath', async () => {
    const actual = await vi.importActual<typeof import('../src/components/operation-graph/opGraphCriticalPath')>(
        '../src/components/operation-graph/opGraphCriticalPath',
    );
    return { ...actual, findCriticalPath: vi.fn(actual.findCriticalPath) };
});

// Imported after the `vi.mock` factories so the stubs are registered first. The
// builder is the real one: the identity assertions below only mean something
// against the node shapes production actually produces.
/* eslint-disable import/first */
import { buildOpGraph } from '../src/components/operation-graph/opGraphBuilder';
import { findCriticalPath } from '../src/components/operation-graph/opGraphCriticalPath';
import { getDeviceEdgeId, getDeviceNodeId } from '../src/components/operation-graph/opGraphDeviceSubgraph';
import OperationGraphReactFlow from '../src/components/operation-graph/OperationGraphReactFlow';
import { PERF_BAR_COLOR_VAR, PERF_BAR_SCALE_VAR } from '../src/components/operation-graph/opGraphPerfOverlay';
import { GRAPH_ZOOM_VAR } from '../src/components/operation-graph/opGraphZoom';
import { NO_PERF_DATA_LABEL } from '../src/definitions/PerfOverlayStatus';
import { formatDuration } from '../src/functions/formatting';
// Imported, where opGraphRevealPan.spec hard-codes 48: that spec pins the value, these pin the view applying it.
import {
    type GraphBounds,
    REVEALED_NODE_CLASS,
    REVEAL_MARGIN_PX,
    SIDE_CLASS,
    SIDE_STRETCHED_CLASS,
    absolutePositionsOf,
    boundsOfNodes,
    entryViewport,
} from '../src/components/operation-graph/opGraphRevealPan';
import { weightFanIdCovers } from '../src/components/operation-graph/opGraphWeightFans';
import type { PerfOverlaySource } from '../src/functions/perfOverlay';
import {
    activePerformanceReportAtom,
    activeProfilerReportAtom,
    criticalPathScopeAtom,
    hotOpsSettingsAtom,
    isHotOpsEnabledAtom,
} from '../src/store/app';
import {
    DEFAULT_HOT_OPS_SETTINGS,
    HOT_OPS_ENABLED_STORAGE_KEY,
    HOT_OPS_NO_RANK_LABEL,
    HOT_OPS_TITLE,
} from '../src/definitions/HotOps';
import type { ReportFolder } from '../src/definitions/Reports';
import { dropFocusFromUnfocusable, ignoreFocusOnUnfocusable } from './helpers/focusFixup';
import axiosInstance from '../src/libs/axiosInstance';
import { OPERATION_DETAIL_QUERY_KEY } from '../src/definitions/ReportQueryKeys';
import { operationDetailQueryOptions } from '../src/hooks/useAPI';
/* eslint-enable import/first */

const FILTER_DEBOUNCE_MS = 120;

// A chain, so every op is connected and survives the builder's isolated-op drop.
// Two `matmul` names give a filter something to match that is a strict subset.
const OPERATION_LIST: GraphFixtureOperation[] = [
    operation(1, 'matmul_a', [2]),
    operation(2, 'add_b', [3]),
    operation(3, 'matmul_c', [4]),
    operation(4, 'relu_d', [5]),
    operation(5, 'softmax_e', []),
];

// One map per list, as `GraphView` memoises it: a fresh map per render would read as
// new summaries and rebuild the graph on every rerender.
const summaryMaps = new WeakMap<readonly GraphFixtureOperation[], ReturnType<typeof summariesFor>>();
const summaryByIdFor = (operations: readonly GraphFixtureOperation[]) => {
    let summaryById = summaryMaps.get(operations);
    if (summaryById === undefined) {
        summaryById = summariesFor(operations);
        summaryMaps.set(operations, summaryById);
    }
    return summaryById;
};

// Fresh per test, holding the detail of every operation a test hands the graph, so an
// expand draws its device operations without a request. #2460
let queryClient = new QueryClient();

const withDetails = (operations: readonly GraphFixtureOperation[], element: ReactNode) => {
    seedOperationDetails(queryClient, operations, getDefaultStore().get(activeProfilerReportAtom));
    return <QueryClientProvider client={queryClient}>{element}</QueryClientProvider>;
};

const sourceFor = (operations: GraphFixtureOperation[]) =>
    operations.map((op) => ({
        id: op.id,
        name: op.name,
        fileIdentifier: op.operationFileIdentifier,
        outputs: op.outputs.map((tensor) => ({
            edgeLabel: '[1, 32]',
            consumers: tensor.consumers,
            tensorId: tensor.id,
        })),
        deviceOperationCount: summaryByIdFor(operations).get(op.id)?.graph_device_operation_count ?? 0,
    }));

// The worker's reply: it clears the build flag and delivers the graph in one handler, so one `act`.
const replyWith = (source: OpGraphSourceOperation[], deviceSubgraphs: OpGraphDeviceSubgraph[] = []) => {
    act(() => {
        harness.setIsBuilding?.(false);
        harness.onBuilt?.(buildOpGraph(source, { hideDeallocate: true, deviceSubgraphs }));
    });
};

// The worker's spinner delay running out: from here the view treats the graph as rebuilding.
const startBuild = () => {
    act(() => {
        harness.setIsBuilding?.(true);
    });
};

const graphElement = (operations = OPERATION_LIST, perfRows?: PerfOverlaySource[], operationId?: number) =>
    withDetails(
        operations,
        <MemoryRouter>
            <OperationGraphReactFlow
                operationList={operations}
                summaryById={summaryByIdFor(operations)}
                perfRows={perfRows}
                isPerfReportLoaded={perfRows !== undefined}
                operationId={operationId}
            />
        </MemoryRouter>,
    );

const renderGraph = (operations = OPERATION_LIST, perfRows?: PerfOverlaySource[], operationId?: number) => {
    const view = render(graphElement(operations, perfRows, operationId));
    // The worker is stubbed, so the view only receives a graph when a test says
    // so; this is the reply the mount's own `runBuild` would have produced.
    replyWith(harness.sourceOperations ?? sourceFor(operations));
    return view;
};

const lastFlowRender = () => flowRenders[flowRenders.length - 1];

const nodeById = (nodes: OpGraphFlowNode[], id: string) => {
    const found = nodes.find((node) => node.id === id);
    expect(found, `node ${id} missing`).toBeDefined();
    return found as OpGraphFlowNode;
};

const typeFilter = (query: string) => {
    fireEvent.change(screen.getByPlaceholderText('ID or name (substring)'), { target: { value: query } });
    act(() => {
        vi.advanceTimersByTime(FILTER_DEBOUNCE_MS);
    });
};

// Scoped to the list: the details heading carries the same title once an op is selected.
const slowestRow = (title: string) =>
    within(screen.getByRole('region', { name: 'Slowest operations' })).getByTitle(title);
const lastAskedExpandedIds = () => (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
// How far right a drawn node reaches on the pane at `viewport`, through any container it sits in. #2028
const paneRightEdge = (nodeId: string, viewport: { x: number; zoom: number }) => {
    const { nodes } = lastFlowRender();
    const x = absolutePositionsOf(nodes).get(nodeId)?.x ?? Number.NaN;
    return (x + (nodeById(nodes, nodeId).width ?? 0)) * viewport.zoom + viewport.x;
};
// The viewport the first pan wrote, which most of the pan assertions below read.
const firstPan = () => (setViewport.mock.calls[0] as unknown as [{ x: number; y: number; zoom: number }])[0];
// How far right a store node at graph x `graphX` reaches on the pane after the first pan.
const storeNodeRightEdge = (graphX: number) => (graphX + STORE_NODE.width) * PANNED_ZOOM + firstPan().x;
const expectClearOfSide = (rightEdge: number) => expect(rightEdge).toBeLessThanOrEqual(PANE.width - SIDE_WIDTH);
const sideColumn = () => document.querySelector(`.${SIDE_CLASS}`);
// Puts `nodeId` at x 800–850, clear of the pane edge but in the band the column takes from 700. At y 400 it sits
// below the list alone, so only a selection, which stretches the column down the pane, puts the column over it.
const renderWithNodeInColumnBand = (nodeId: string, { withList = false } = {}) => {
    absolutePositionById.set(nodeId, { x: 1600, y: 800 });
    const view = renderGraph(OPERATION_LIST, withList ? PERF_ROWS : undefined);
    if (withList) {
        fireEvent.click(hotOpsSwitch());
    } else {
        expect(sideColumn()).toBeNull();
    }
    setViewport.mockClear();
    return view;
};
// One pan, sideways only, that leaves the node `renderWithNodeInColumnBand` placed beside the stretched column.
const expectPannedClearOfDetails = () => {
    expect(sideColumn()).toHaveClass(SIDE_STRETCHED_CLASS);
    expect(setViewport).toHaveBeenCalledTimes(1);
    expectClearOfSide(storeNodeRightEdge(1600));
    expect(firstPan().y).toBe(0);
};

const emitNodeChanges = (changes: NodeChange<OpGraphFlowNode>[]) => {
    act(() => {
        harness.onNodesChange?.(changes);
    });
};

const hoverNode = (id: string) => {
    act(() => {
        harness.onNodeMouseEnter?.({ clientX: 20, clientY: 30 }, nodeById(lastFlowRender().nodes, id));
    });
};

const perfRowsFor = (operations: GraphFixtureOperation[]): PerfOverlaySource[] =>
    operations.map((op) => ({ id: op.id, device_time: op.id * 10 }));

const PERF_ROWS = perfRowsFor(OPERATION_LIST);

// Two routes from op 1 to op 4, so the graph has ops on the path and ops beside
// it. `OPERATION_LIST` is a chain, which puts every node on the path and would let
// an unconditionally applied highlight pass every assertion below.
const BRANCHING_OPERATION_LIST: GraphFixtureOperation[] = [
    operation(1, 'entry_a', [2, 3]),
    operation(2, 'quick_b', [4]),
    operation(3, 'slow_c', [4]),
    operation(4, 'exit_d', []),
];

// 1 → 3 → 4 costs 120ns against the 25ns of 1 → 2 → 4, so op 2 is the one op the
// highlight must leave alone.
const BRANCHING_PERF_ROWS: PerfOverlaySource[] = [
    { id: 1, device_time: 10 },
    { id: 2, device_time: 5 },
    { id: 3, device_time: 100 },
    { id: 4, device_time: 10 },
];

const edgeBetween = (edges: OpGraphFlowEdge[], source: string, target: string) => {
    const found = edges.find((edge) => edge.source === source && edge.target === target);
    expect(found, `edge ${source} → ${target} missing`).toBeDefined();
    return found as OpGraphFlowEdge;
};

// By the operations the edge joins, which reads the same whether an end renders
// collapsed or as a device operation inside an expanded box.
const edgeJoining = (edges: OpGraphFlowEdge[], source: number, target: number) => {
    const found = edges.find(
        (edge) => edge.data?.sourceOperationId === source && edge.data?.targetOperationId === target,
    );
    expect(found, `edge ${source} → ${target} missing`).toBeDefined();
    return found as OpGraphFlowEdge;
};

// Two device operations named so a filter would match them if children ever
// entered the match set, entered on the tensor `producerId` handed down and left
// on the expanded operation's own output tensor.
const deviceSubgraphFor = (operationId: number, producerId: number): OpGraphDeviceSubgraph => {
    const head = getDeviceNodeId(operationId, 1);
    const tail = getDeviceNodeId(operationId, 2);
    return {
        operationId,
        nodes: [
            { id: head, label: 'matmul_head_device_op()' },
            { id: tail, label: 'matmul_tail_device_op()' },
        ],
        edges: [{ id: getDeviceEdgeId(operationId, 1, 2, 9), source: head, target: tail, label: 'T9 [1, 32]' }],
        entryNodeIdByTensorId: { [producerId * 10]: head },
        exitNodeIdByTensorId: { [operationId * 10]: tail },
        entryFallbackNodeId: head,
        exitFallbackNodeId: tail,
    };
};

// What the worker replies with once a box is open. Overlay-invariant tests still
// inject the graph this way so they don't depend on the click path.
const rebuildWith = (operations: GraphFixtureOperation[], deviceSubgraphs: OpGraphDeviceSubgraph[]) => {
    replyWith(harness.sourceOperations ?? sourceFor(operations), deviceSubgraphs);
};

const hasClass = (element: { className?: string }, className: string) =>
    (element.className ?? '').split(' ').includes(className);

const perfScaleOf = (node: OpGraphFlowNode) =>
    (node.style as Record<string, unknown> | undefined)?.[PERF_BAR_SCALE_VAR];

const perfColorOf = (node: OpGraphFlowNode) =>
    (node.style as Record<string, unknown> | undefined)?.[PERF_BAR_COLOR_VAR];

// One store publish, as d3-zoom produces on a wheel frame.
const setFlowZoom = (zoom: number) => {
    flowTransform.current = [0, 0, zoom];
    act(() => {
        flowStoreListeners.forEach((listener) => listener({ transform: flowTransform.current }));
    });
};

// jsdom serialises an inline `background-color` as `rgb(...)`, so the hex the graph
// writes has to go through the same normalisation before comparing.
const asRenderedColor = (color: string) => {
    const probe = document.createElement('div');
    probe.style.backgroundColor = color;
    return probe.style.backgroundColor;
};

// By role, because the legend the overlay renders carries an `aria-label` that
// starts the same way.
const overlaySwitch = () => screen.getByRole('checkbox', { name: /^Perf overlay/ }) as HTMLInputElement;

const enableOverlay = () => fireEvent.click(overlaySwitch());
const hotOpsSwitch = () => screen.getByRole('checkbox', { name: /^Slowest operations/ }) as HTMLInputElement;
const listControl = (label: string) =>
    within(screen.getByRole('region', { name: 'Slowest operations' })).getByText(label);
const markSwitch = () => screen.getByRole('checkbox', { name: 'Mark on graph' });
// The list, then marking on it: how most of the marking tests open.
const enableHotOpsMarking = () => {
    fireEvent.click(hotOpsSwitch());
    fireEvent.click(markSwitch());
};
const hotRankOf = (id: string) => nodeById(lastFlowRender().nodes, id).data.hotRank;
// Found by accessible name, which is what reads a badge out; the digits are what it shows.
const hotRankBadges = () =>
    screen.queryAllByLabelText(new RegExp(`^${HOT_OPS_TITLE}: `)).map((badge) => badge.textContent);

const nextFrame = () => {
    act(() => {
        vi.advanceTimersToNextFrame();
    });
};

const criticalPathSwitch = () => screen.getByRole('checkbox', { name: /^Highlight critical path/ }) as HTMLInputElement;

const enableCriticalPath = () => fireEvent.click(criticalPathSwitch());

beforeEach(() => {
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    vi.useFakeTimers();
    runBuild.mockClear();
    applyNodeChanges.mockClear();
    vi.mocked(findCriticalPath).mockClear();
    flowRenders.length = 0;
    harness.onBuilt = null;
    harness.sourceOperations = null;
    harness.setIsBuilding = null;
    setCenter.mockClear();
    setViewport.mockClear();
    knownNodeIds.clear();
    flowStoreLag.isBlind = false;
    absolutePositionById.clear();
    viewportState.current = { x: 0, y: 0, zoom: PANNED_ZOOM };
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(measuredWithPaneAt(0));
    harness.setNodes = null;
    harness.setEdges = null;
    harness.onNodeClick = null;
    harness.onNodeDoubleClick = null;
    harness.onNodesChange = null;
    harness.onNodeMouseEnter = undefined;
    harness.onNodeMouseLeave = undefined;
    harness.onPaneClick = null;
    flowTransform.current = [0, 0, 1];
    flowStoreListeners.clear();
    sessionStorage.clear();
    // No `Provider` here, so the view reads the default store and report state
    // would otherwise carry into the next test.
    getDefaultStore().set(activePerformanceReportAtom, null);
    getDefaultStore().set(activeProfilerReportAtom, null);
    // Scoping makes critical-path intent inert against a different report, but two
    // tests using the same fixture paths are the same scope, so it still needs
    // clearing.
    getDefaultStore().set(criticalPathScopeAtom, null);
    getDefaultStore().set(isHotOpsEnabledAtom, false);
    getDefaultStore().set(hotOpsSettingsAtom, DEFAULT_HOT_OPS_SETTINGS);
});

afterEach(() => {
    cleanup();
    vi.useRealTimers();
});

describe('OperationGraphReactFlow rebuild triggers', () => {
    it('lays out once for a mount', () => {
        renderGraph();

        expect(runBuild).toHaveBeenCalledTimes(1);
    });

    it('does not relayout for a filter query', () => {
        renderGraph();
        runBuild.mockClear();

        typeFilter('matmul');

        // Filtering dims nodes that are already laid out. Routing it through the
        // build would run Dagre per debounce window on the full graph.
        expect(runBuild).not.toHaveBeenCalled();
    });

    it('does not relayout for a filter mode change', () => {
        renderGraph();
        typeFilter('matmul');
        runBuild.mockClear();

        fireEvent.click(screen.getByLabelText('Switch to regex mode'));

        expect(runBuild).not.toHaveBeenCalled();
    });

    it('does not relayout for a selection', () => {
        renderGraph();
        runBuild.mockClear();

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });

        expect(runBuild).not.toHaveBeenCalled();
    });

    it('does not relayout for stepping through matches', () => {
        renderGraph();
        typeFilter('matmul');
        runBuild.mockClear();

        fireEvent.click(screen.getByLabelText('Next match'));
        fireEvent.click(screen.getByLabelText('Next match'));

        expect(runBuild).not.toHaveBeenCalled();
    });

    it('relayouts when hide-deallocate is toggled, because the node set changes', () => {
        renderGraph();
        runBuild.mockClear();

        fireEvent.click(screen.getByLabelText('Hide deallocate ops'));

        expect(runBuild).toHaveBeenCalledTimes(1);
        expect(runBuild).toHaveBeenLastCalledWith({
            hideDeallocate: false,
            deviceSubgraphs: [],
            expandedBlockIds: undefined,
            grouping: OpGraphGrouping.REPEATS,
            collapseWeightLoads: true,
        });
    });

    it('relayouts when the report changes', () => {
        const { rerender } = renderGraph();
        runBuild.mockClear();

        rerender(graphElement([operation(9, 'conv_x', [10]), operation(10, 'add_y', [])]));

        expect(runBuild).toHaveBeenCalledTimes(1);
    });
});

describe('OperationGraphReactFlow keyboard selection', () => {
    // Enter or Space on a focused node is handled inside React Flow: it emits a
    // select change and never calls `onNodeClick`. Before this was read, the ring
    // moved and nothing else did — no panel, no neighbour highlight, no cursor.
    it('adopts a selection reported without a click', () => {
        renderGraph();
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

        const { nodes } = lastFlowRender();
        expect(nodeById(nodes, '3').className).toContain('op-graph-node-selected');
        // The neighbour highlight is derived from app state, so its arrival is what
        // proves the selection reached the app and not just React Flow's store.
        expect(nodeById(nodes, '2').className).toContain('op-graph-node-input');
        expect(nodeById(nodes, '4').className).toContain('op-graph-node-output');
    });

    it('mirrors the selection back so React Flow agrees about what is selected', () => {
        renderGraph();

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '4'));
        });

        const { nodes } = lastFlowRender();
        expect(nodeById(nodes, '4').selected).toBe(true);
        expect(nodes.filter((node) => node.selected === true)).toHaveLength(1);
    });

    it('clears the selection when an unselect is reported with nothing replacing it', () => {
        renderGraph();
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

        // Escape on the focused node, which React Flow turns into a bare unselect.
        emitNodeChanges([{ type: 'select', id: '3', selected: false }]);

        expect(lastFlowRender().nodes.some((node) => node.selected === true)).toBe(false);
    });

    it('keeps select changes out of the node array so selection has one source', () => {
        renderGraph();
        applyNodeChanges.mockClear();

        emitNodeChanges([
            { type: 'select', id: '3', selected: true },
            { type: 'position', id: '3', position: { x: 1, y: 2 } },
        ]);

        expect(applyNodeChanges).toHaveBeenCalledTimes(1);
        expect(applyNodeChanges).toHaveBeenCalledWith([{ type: 'position', id: '3', position: { x: 1, y: 2 } }]);
    });

    it('forwards a drag frame without rebuilding the change array', () => {
        renderGraph();
        applyNodeChanges.mockClear();
        const changes: NodeChange<OpGraphFlowNode>[] = [{ type: 'position', id: '1', position: { x: 3, y: 4 } }];

        emitNodeChanges(changes);

        expect(applyNodeChanges).toHaveBeenCalledWith(changes);
    });
});

describe('OperationGraphReactFlow filter dimming', () => {
    const matchedNodeIds = () =>
        lastFlowRender()
            .nodes.filter((node) => hasClass(node, 'op-graph-node-match'))
            .map((node) => node.id);

    it('marks the matched set and leaves the rest of the elements untouched', () => {
        renderGraph();

        typeFilter('matmul');

        const { nodes } = lastFlowRender();
        expect(nodeById(nodes, '3').className).toContain('op-graph-node-match');
        expect(nodeById(nodes, '4').className ?? '').not.toContain('op-graph-node-match');
        // The dim itself is the container's job, so nothing should have grown an
        // inline opacity on the way through.
        expect(nodes.every((node) => node.style?.opacity === undefined)).toBe(true);
    });

    it('finds a node by the id it shows', () => {
        renderGraph();

        typeFilter('3');

        expect(matchedNodeIds()).toEqual(['3']);
    });

    it('finds a name from its start, though the node shows its id first', () => {
        renderGraph();

        typeFilter('^matmul');
        fireEvent.click(screen.getByLabelText('Switch to regex mode'));

        expect(matchedNodeIds()).toEqual(['1', '3']);
    });

    it('flags the container so the stylesheet can dim the non-matches', () => {
        const { container } = renderGraph();
        expect(container.querySelector('.op-graph-filtering')).toBeNull();

        typeFilter('matmul');

        expect(container.querySelector('.op-graph-filtering')).not.toBeNull();
    });

    it('keeps non-matching nodes byte-for-byte across a drag frame', () => {
        renderGraph();
        typeFilter('matmul');
        const before = lastFlowRender().nodes;

        // What React Flow hands back mid-drag: a new array, a new object for the
        // node under the pointer, and the other several hundred untouched. Any
        // per-non-match styling turns that into a full re-render of the canvas.
        act(() => {
            harness.setNodes?.((previous) =>
                previous.map((node) => (node.id === '1' ? { ...node, position: { x: 5, y: 5 } } : node)),
            );
        });

        const after = lastFlowRender().nodes;
        expect(after).not.toBe(before);
        expect(nodeById(after, '4')).toBe(nodeById(before, '4'));
        expect(nodeById(after, '5')).toBe(nodeById(before, '5'));
    });
});

describe('OperationGraphReactFlow perf overlay identity', () => {
    // The overlay patches every linked node rather than the handful a filter or a
    // selection touches, so it is the case where re-dressing nodes per render
    // costs a full canvas re-render instead of a few nodes.
    it('keeps untouched nodes byte-for-byte across a drag frame', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();
        const before = lastFlowRender().nodes;
        // Without this the drag assertion below would pass on an overlay that
        // never applied anything.
        expect(perfScaleOf(nodeById(before, '4'))).toBeDefined();

        act(() => {
            harness.setNodes?.((previous) =>
                previous.map((node) => (node.id === '1' ? { ...node, position: { x: 5, y: 5 } } : node)),
            );
        });

        const after = lastFlowRender().nodes;
        expect(after).not.toBe(before);
        expect(nodeById(after, '4')).toBe(nodeById(before, '4'));
        expect(nodeById(after, '5')).toBe(nodeById(before, '5'));
    });

    it('re-dresses the nodes when the scores themselves change', () => {
        const { rerender } = renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();
        const before = lastFlowRender().nodes;

        rerender(
            graphElement(
                OPERATION_LIST,
                PERF_ROWS.map((row) => ({ ...row, device_time: (row.device_time ?? 0) * 100 })),
            ),
        );

        // The cache is keyed on the patch identity, so a new ramp has to reach
        // React Flow even though the node objects behind it never changed.
        expect(nodeById(lastFlowRender().nodes, '4')).not.toBe(nodeById(before, '4'));
    });
});

// Intent is scoped to the report it was enabled for, and the switch reads derived
// active state, so the reset has to clear intent itself rather than rely on the
// overlay going quiet. The rows stay linked throughout, which is what makes the
// switch a faithful read of intent here.
describe('OperationGraphReactFlow perf overlay report scope', () => {
    const reportFolder = (name: string) => ({ path: `/reports/${name}`, reportName: name }) as ReportFolder;

    const setReport = (atom: typeof activeProfilerReportAtom, report: ReportFolder | null) => {
        act(() => {
            getDefaultStore().set(atom, report);
        });
    };

    it('drops the overlay when the profiler report changes', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();
        expect(overlaySwitch().checked).toBe(true);

        setReport(activeProfilerReportAtom, reportFolder('resnet50'));

        expect(overlaySwitch().checked).toBe(false);
    });

    it('drops the overlay when the performance report changes', () => {
        // A perf swap is the more dangerous of the two: the graph is unchanged, so
        // a stale overlay looks plausible while encoding a different run.
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();

        setReport(activePerformanceReportAtom, reportFolder('resnet50-perf'));

        expect(overlaySwitch().checked).toBe(false);
        // The encoding has to go with it, not just the control.
        expect(perfScaleOf(nodeById(lastFlowRender().nodes, '4'))).toBeUndefined();
    });

    it('does not re-enable itself when a report is swapped back', () => {
        const first = reportFolder('resnet50');
        renderGraph(OPERATION_LIST, PERF_ROWS);
        setReport(activeProfilerReportAtom, first);
        enableOverlay();
        setReport(activeProfilerReportAtom, reportFolder('bert'));

        expect(overlaySwitch().checked).toBe(false);

        setReport(activeProfilerReportAtom, first);

        expect(overlaySwitch().checked).toBe(false);
    });

    it('leaves the overlay alone while the reports hold still', () => {
        // A reset firing on every render would make the switch unusable.
        const report = reportFolder('resnet50');
        renderGraph(OPERATION_LIST, PERF_ROWS);
        setReport(activeProfilerReportAtom, report);
        enableOverlay();
        setReport(activeProfilerReportAtom, report);

        expect(overlaySwitch().checked).toBe(true);
    });

    it('survives the same report arriving as a rebuilt object', () => {
        // Restoring an instance or refetching writes a fresh `ReportFolder` for the
        // report already loaded, which reference equality read as a swap.
        renderGraph(OPERATION_LIST, PERF_ROWS);
        setReport(activeProfilerReportAtom, reportFolder('resnet50'));
        enableOverlay();
        setReport(activeProfilerReportAtom, reportFolder('resnet50'));

        expect(overlaySwitch().checked).toBe(true);
    });
});

// The perf bar, the rank badge and the critical path's overview stroke divide by this to hold a screen size.
// `opGraphPerfBarStyles.spec.ts` and `opGraphNodeStyles.spec.ts` check the SCSS reads it; these, that something writes it.
describe('OperationGraphReactFlow zoom compensation', () => {
    const graphRoot = (container: HTMLElement) =>
        container.querySelector<HTMLElement>('.operation-graph-react-flow') as HTMLElement;

    const publishedZoom = (container: HTMLElement) => graphRoot(container).style.getPropertyValue(GRAPH_ZOOM_VAR);

    // Bucketed, so near the zoom rather than equal to it: the contract is the tolerance, not the bucket boundaries.
    const expectPublishedNear = (container: HTMLElement, zoom: number) => {
        const published = Number(publishedZoom(container));
        expect(published).toBeGreaterThan(zoom * 0.95);
        expect(published).toBeLessThan(zoom * 1.05);
    };

    it('publishes the current zoom when the overlay turns on', () => {
        const { container } = renderGraph(OPERATION_LIST, PERF_ROWS);
        expect(publishedZoom(container)).toBe('');

        enableOverlay();

        expect(publishedZoom(container)).toBe('1');
    });

    it('leaves it unpublished for a marking left on while the list is off', () => {
        getDefaultStore().set(hotOpsSettingsAtom, { ...DEFAULT_HOT_OPS_SETTINGS, markOnGraph: true });
        const { container } = renderGraph(OPERATION_LIST, PERF_ROWS);
        expect(publishedZoom(container)).toBe('');

        fireEvent.click(hotOpsSwitch());

        expect(publishedZoom(container)).toBe('1');
        expect(hotRankBadges()).not.toEqual([]);
    });

    it('publishes it for the slowest-operations badges without the overlay (#2085)', () => {
        const { container } = renderGraph(OPERATION_LIST, PERF_ROWS);
        fireEvent.click(hotOpsSwitch());
        expect(publishedZoom(container)).toBe('');

        fireEvent.click(markSwitch());

        expect(publishedZoom(container)).toBe('1');
    });

    it('republishes when a gesture crosses a bucket', () => {
        const { container } = renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();

        setFlowZoom(0.3);

        expectPublishedNear(container, 0.3);
    });

    it('republishes for the badges alone when a gesture crosses a bucket', () => {
        const { container } = renderGraph(OPERATION_LIST, PERF_ROWS);
        enableHotOpsMarking();

        setFlowZoom(0.3);

        expectPublishedNear(container, 0.3);
    });

    it.each<[string, () => void]>([
        ['the badges', enableHotOpsMarking],
        ['the critical path', enableCriticalPath],
    ])('keeps publishing for %s once the overlay is switched off', (_, turnOn) => {
        const { container } = renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableOverlay();
        turnOn();

        fireEvent.click(overlaySwitch());
        setFlowZoom(0.3);

        expectPublishedNear(container, 0.3);
        // The input that kept it changed, so it must neither drop nor double the subscription.
        expect(flowStoreListeners.size).toBe(1);
    });

    it('coalesces sub-bucket frames into a single write', () => {
        const { container } = renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();
        const setProperty = vi.spyOn(graphRoot(container).style, 'setProperty');

        // d3-zoom emits a new scale nearly every frame. The property is inherited by
        // every node's bar, so an unquantised write invalidates style graph-wide per
        // frame — the jank lands at exactly the overview zooms this exists for.
        setFlowZoom(1.01);
        setFlowZoom(1.02);
        setFlowZoom(1.03);

        expect(setProperty).not.toHaveBeenCalled();

        setFlowZoom(1.5);

        expect(setProperty).toHaveBeenCalledTimes(1);
    });

    it('never publishes a zero, which would invalidate the bar geometry', () => {
        // The bar sizes with `calc(2px / var(--op-graph-zoom))`: invalid at 0,
        // so the declaration would drop and the bar vanish at MIN_ZOOM. Absolute
        // quantisation steps round the whole overview range to zero.
        const { container } = renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();

        setFlowZoom(0.02);

        expectPublishedNear(container, 0.02);
    });

    it.each<[string, () => void, () => void]>([
        ['the overlay is switched off', enableOverlay, () => fireEvent.click(overlaySwitch())],
        ['marking is unticked with the overlay off', enableHotOpsMarking, () => fireEvent.click(markSwitch())],
        ['the list goes off with marking on', enableHotOpsMarking, () => fireEvent.click(hotOpsSwitch())],
        ['the critical path is switched off', enableCriticalPath, () => fireEvent.click(criticalPathSwitch())],
    ])('unsubscribes when %s', (_, turnOn, turnOff) => {
        const { container } = renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        turnOn();
        setFlowZoom(2);
        const lastPublished = publishedZoom(container);
        expect(lastPublished).not.toBe('');

        turnOff();
        setFlowZoom(0.5);

        expect(flowStoreListeners.size).toBe(0);
        expect(publishedZoom(container)).toBe(lastPublished);
    });

    it('publishes the current zoom as the critical path turns on, which holds its width with it (#1902)', () => {
        const { container } = renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        setFlowZoom(0.05);
        expect(publishedZoom(container)).toBe('');

        enableCriticalPath();

        // No zoom event since the switch, so this is the toggle's own write rather than the subscriber's.
        expectPublishedNear(container, 0.05);
    });

    it('republishes for the critical path alone when a gesture crosses a bucket', () => {
        const { container } = renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableCriticalPath();

        setFlowZoom(0.05);

        expectPublishedNear(container, 0.05);
    });

    it('hands React Flow nothing new when a zoom takes the path into overview', () => {
        // Only the subscription is live here (`useStore` is a static stub), so this pins that it sets no state.
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableCriticalPath();
        const rendersBefore = flowRenders.length;

        setFlowZoom(0.05);
        setFlowZoom(1);

        expect(flowRenders).toHaveLength(rendersBefore);
    });

    it('drops the badges and the subscription when the perf data goes', () => {
        const { rerender } = renderGraph(OPERATION_LIST, PERF_ROWS);
        enableHotOpsMarking();
        expect(hotRankBadges()).not.toEqual([]);

        rerender(graphElement(OPERATION_LIST));

        expect(hotRankBadges()).toEqual([]);
        expect(flowStoreListeners.size).toBe(0);
    });

    it('drops the subscription for the critical path when the perf data goes', () => {
        const { rerender } = renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableCriticalPath();
        expect(flowStoreListeners.size).toBe(1);

        rerender(graphElement(BRANCHING_OPERATION_LIST));

        expect(flowStoreListeners.size).toBe(0);
    });
});

// The panel is the only keyboard-reachable route to the metric, and its props are
// assembled here rather than in the leaf that renders them.
describe('OperationGraphReactFlow perf overlay panel wiring', () => {
    const metricValue = () => screen.getByText('Kernel duration').nextElementSibling as HTMLElement;

    it('hands the selected op its duration and the colour the graph drew it with', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();

        emitNodeChanges([{ type: 'select', id: '4', selected: true }]);

        expect(metricValue()).toHaveTextContent(formatDuration(40_000));
        const swatch = metricValue().querySelector<HTMLElement>('.perf-overlay-op-metric-swatch');
        // Same colour the node carries, so the two encodings cannot disagree.
        const nodeColor = perfColorOf(nodeById(lastFlowRender().nodes, '4'));
        expect(swatch?.style.backgroundColor).toBe(asRenderedColor(String(nodeColor)));
    });

    it('reads no data for an op the perf report never mentioned', () => {
        // Hard-coding the props to `undefined` would make every op in the report
        // read this way with the whole suite still green.
        renderGraph(
            OPERATION_LIST,
            PERF_ROWS.filter((row) => row.id !== 4),
        );
        enableOverlay();

        emitNodeChanges([{ type: 'select', id: '4', selected: true }]);

        expect(metricValue()).toHaveTextContent(NO_PERF_DATA_LABEL);
        expect(metricValue().querySelector('.perf-overlay-op-metric-swatch')).toBeNull();
    });
});

describe('OperationGraphReactFlow slowest operations list', () => {
    const listHeading = () => screen.queryByRole('heading', { name: 'Slowest operations' });
    const listedIds = () =>
        Array.from(document.querySelectorAll('.op-graph-hot-ops-id'), (cell) => Number(cell.textContent));
    it('shows the list, slowest first, once its switch is on', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        expect(listHeading()).toBeNull();

        fireEvent.click(hotOpsSwitch());

        expect(listHeading()).toBeInTheDocument();
        expect(listedIds()).toEqual([5, 4, 3, 2, 1]);
    });

    // The list reads perf state only, so none of it may reach the layout worker.
    it('does not relayout when its switch is turned on', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        runBuild.mockClear();

        fireEvent.click(hotOpsSwitch());

        expect(listHeading()).toBeInTheDocument();
        expect(runBuild).not.toHaveBeenCalled();
    });

    it.each<[string, () => void]>([
        ['how many rows it shows', () => fireEvent.click(listControl('Top 25'))],
        ['its order', () => fireEvent.click(listControl('By ID'))],
        ['whether ops without perf data show', () => fireEvent.click(listControl('Hide ops without perf data'))],
        ['the op selected from it', () => fireEvent.click(slowestRow('3 matmul_c'))],
    ])('does not relayout for a change to %s', (_, change) => {
        // Op 5 has no perf row, so the hide checkbox is offered.
        renderGraph(
            OPERATION_LIST,
            PERF_ROWS.filter((row) => row.id !== 5),
        );
        fireEvent.click(hotOpsSwitch());
        runBuild.mockClear();

        change();

        expect(runBuild).not.toHaveBeenCalled();
    });

    it('hides the list again once its switch is off', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        fireEvent.click(hotOpsSwitch());

        fireEvent.click(hotOpsSwitch());

        expect(listHeading()).toBeNull();
    });

    it('opens with the list the session left on', () => {
        sessionStorage.setItem(HOT_OPS_ENABLED_STORAGE_KEY, 'true');

        renderGraph(OPERATION_LIST, PERF_ROWS);

        expect(hotOpsSwitch()).toBeChecked();
        expect(listHeading()).toBeInTheDocument();
    });

    it('reads a stored flag it does not recognise as off', () => {
        sessionStorage.setItem(HOT_OPS_ENABLED_STORAGE_KEY, '"yes"');

        renderGraph(OPERATION_LIST, PERF_ROWS);

        expect(hotOpsSwitch()).not.toBeChecked();
        expect(listHeading()).toBeNull();
    });

    it('stays hidden for a report that does not line up, even if it was left on', () => {
        getDefaultStore().set(isHotOpsEnabledAtom, true);

        renderGraph(OPERATION_LIST, [{ id: 900, device_time: 10 }]);

        expect(listHeading()).toBeNull();
        expect(hotOpsSwitch()).toBeDisabled();
        expect(hotOpsSwitch()).not.toBeChecked();
    });

    it('selects the op a row names and shows its details below', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        fireEvent.click(hotOpsSwitch());

        fireEvent.click(slowestRow('3 matmul_c'));

        expect(screen.getByRole('heading', { name: '3 matmul_c' })).toBeInTheDocument();
        expect(slowestRow('3 matmul_c')).toHaveAttribute('aria-current', 'true');
        // The selection reaches the graph too, not just the panel.
        expect(nodeById(lastFlowRender().nodes, '3').selected).toBe(true);
    });

    it('brings a located node out from behind the list', () => {
        // Clear of the pane edge, so a reveal that ignored the column would not move at all.
        renderWithNodeInColumnBand('3', { withList: true });

        fireEvent.click(slowestRow('3 matmul_c'));

        expectPannedClearOfDetails();
    });

    it('pans a row picked again only as far as it needs', () => {
        renderWithNodeInColumnBand('3', { withList: true });
        fireEvent.click(slowestRow('3 matmul_c'));
        setViewport.mockClear();
        runBuild.mockClear();

        fireEvent.click(slowestRow('3 matmul_c'));

        expectPannedClearOfDetails();
        expect(runBuild).not.toHaveBeenCalled();
    });

    // The list alone no longer spans the pane, so the graph below it takes clicks and drags. #2087
    describe('side column height', () => {
        it('stretches down the pane only while an op is selected', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            expect(sideColumn()).not.toHaveClass(SIDE_STRETCHED_CLASS);

            fireEvent.click(slowestRow('3 matmul_c'));
            expect(sideColumn()).toHaveClass(SIDE_STRETCHED_CLASS);

            act(() => {
                harness.onPaneClick?.();
            });
            expect(sideColumn()).not.toHaveClass(SIDE_STRETCHED_CLASS);
            expect(listHeading()).toBeInTheDocument();
        });

        it('stretches down the pane for the details alone', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);

            emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

            expect(listHeading()).toBeNull();
            expect(sideColumn()).toHaveClass(SIDE_STRETCHED_CLASS);
        });

        // Op 3 is the filter's one match: its node goes at (x, y), and Next steps to it with the list alone.
        const stepToMatchAt = (x: number, y: number) => {
            absolutePositionById.set('3', { x, y });
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            typeFilter('matmul_c');
            setViewport.mockClear();
            fireEvent.click(screen.getByLabelText('Next match'));
        };

        it('steps to a match below the list alone without panning around it', () => {
            // x 800–850 is the column's band, but y 400 is below the 300 px the list takes.
            stepToMatchAt(1600, 800);

            expect(setViewport).not.toHaveBeenCalled();
        });

        it("measures the list's reach from the pane, which sits below the window's top", () => {
            // The app's own padding puts the pane 15 px down. At y 305 the node is below the
            // list's 300 px only once those 15 px are taken off the column's window bottom.
            vi.mocked(Element.prototype.getBoundingClientRect).mockImplementation(measuredWithPaneAt(15));
            stepToMatchAt(1600, 610);

            expect(setViewport).not.toHaveBeenCalled();
        });

        it('still steps a match out from behind the list alone', () => {
            // y 200 is inside the band the list covers.
            stepToMatchAt(1600, 400);

            expect(setViewport).toHaveBeenCalledTimes(1);
            expectClearOfSide(storeNodeRightEdge(1600));
            // Stepping matches only moves the viewport; the list keeps the column to itself.
            expect(sideColumn()).not.toHaveClass(SIDE_STRETCHED_CLASS);
        });

        it('clears the column for a selection made on the graph, which stretches it too', () => {
            renderWithNodeInColumnBand('3', { withList: true });

            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '3'));
            });

            expectPannedClearOfDetails();
        });

        it('clears the column for a selection made from the keyboard or a box', () => {
            // React Flow reports these as select changes, which reach the pan by another route than a click.
            renderWithNodeInColumnBand('3', { withList: true });

            emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

            expectPannedClearOfDetails();
        });

        it('clears the column for a selection made mid-build, which stretches it with the details shut', () => {
            // The list stays mounted through a build and the selection stretches it, though no details open. #2088
            renderWithNodeInColumnBand('3', { withList: true });
            startBuild();

            emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

            expectPannedClearOfDetails();
        });

        it('clears the column for an operation the toolbar steps to', () => {
            // Op 2 is selected, so stepping on to op 3 has to clear the column the selection stretches.
            renderWithNodeInColumnBand('3', { withList: true });
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '2'));
            });
            setViewport.mockClear();

            fireEvent.click(screen.getByLabelText('Go to next operation 3'));

            expectPannedClearOfDetails();
        });

        it('clears the column for an operation the URL names, whose details open as it renders', () => {
            // The URL's pan reads the column's class, so it holds only while the details open in that render.
            const { rerender } = renderWithNodeInColumnBand('3', { withList: true });

            rerender(graphElement(OPERATION_LIST, PERF_ROWS, 3));

            expectPannedClearOfDetails();
        });

        it('keeps a clicked row in view once the details open and shorten the list', () => {
            // The list ends 200 px down only once the details' class lands, and op 3's row sits
            // 50 px past that, so the scroll has to read the commit that opens the details.
            vi.mocked(Element.prototype.getBoundingClientRect).mockImplementation(function measured(this: Element) {
                if (this.classList?.contains('op-graph-hot-ops-list')) {
                    const isStretched = this.closest(`.${SIDE_CLASS}`)?.classList.contains(SIDE_STRETCHED_CLASS);
                    return stubRect(SIDE_WIDTH, isStretched ? 200 : PANE.height, PANE.width - SIDE_WIDTH);
                }
                if (this.getAttribute?.('title') === '3 matmul_c') {
                    return stubRect(SIDE_WIDTH, 20, PANE.width - SIDE_WIDTH, 230);
                }
                return measuredWithPaneAt(0).call(this);
            });
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            const list = document.querySelector<HTMLElement>('.op-graph-hot-ops-list');

            fireEvent.click(slowestRow('3 matmul_c'));

            expect(list?.scrollTop).toBe(50);
        });

        // Expanding op 3 keeps its corner where it was, which these tests put in the
        // column's band but below the list alone, with the open box clear of the pane edge.
        describe('revealing an expanded operation', () => {
            const operations = OPERATION_LIST.map((op) =>
                op.id === 3 ? withDeviceOperations(op, ['head()', 'body()', 'tail()']) : op,
            );
            const subgraph = deviceSubgraphOf(operations[2]);
            const expandedBox = () => nodeById(lastFlowRender().nodes, '3');

            const expandAt = (paneX: number, paneY: number) => {
                absolutePositionById.set('3', { x: paneX / PANNED_ZOOM, y: paneY / PANNED_ZOOM });
                setViewport.mockClear();
                fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));
                rebuildWith(operations, subgraph === null ? [] : [subgraph]);
                expect(setViewport).toHaveBeenCalledTimes(1);
                return firstPan();
            };

            const boxWidth = () => {
                const graph = buildOpGraph(sourceFor(operations), {
                    hideDeallocate: true,
                    deviceSubgraphs: subgraph === null ? [] : [subgraph],
                });
                return (nodeById(graph.nodes, '3').width ?? 0) * PANNED_ZOOM;
            };

            it('leaves it where it opened when that is below the list alone', () => {
                renderGraph(operations, PERF_ROWS);
                fireEvent.click(hotOpsSwitch());
                const paneX = PANE.width - 60 - boxWidth();

                const viewport = expandAt(paneX, LIST_ONLY_SIDE_HEIGHT + 20);

                expect(expandedBox().position.x * PANNED_ZOOM + viewport.x).toBeCloseTo(paneX, 5);
            });

            it('moves it out from under a column the selection stretches past it', () => {
                renderGraph(operations, PERF_ROWS);
                fireEvent.click(hotOpsSwitch());
                fireEvent.click(slowestRow('1 matmul_a'));
                const paneX = PANE.width - 60 - boxWidth();

                const viewport = expandAt(paneX, LIST_ONLY_SIDE_HEIGHT + 20);

                expectClearOfSide(expandedBox().position.x * PANNED_ZOOM + viewport.x + boxWidth());
            });
        });
    });

    it('colours each swatch as its node is drawn', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();
        fireEvent.click(hotOpsSwitch());

        const swatch = slowestRow('4 relu_d').querySelector<HTMLElement>('.op-graph-hot-ops-swatch');
        expect(swatch?.style.backgroundColor).toBe(
            asRenderedColor(String(perfColorOf(nodeById(lastFlowRender().nodes, '4')))),
        );
    });

    // The list ranks the ops; marking shows where they sit on the graph. #2085
    describe('marking the listed ops on the graph', () => {
        it('badges nothing until asked', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());

            expect(markSwitch()).not.toBeChecked();
            expect(hotRankBadges()).toEqual([]);
        });

        it('badges each op the list shows with its rank', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());

            fireEvent.click(markSwitch());

            // Op N takes N × 10 µs, so op 5 is the slowest.
            expect(['1', '2', '3', '4', '5'].map(hotRankOf)).toEqual([5, 4, 3, 2, 1]);
            expect(hotRankBadges().sort()).toEqual(['1', '2', '3', '4', '5']);
            const slowest = within(renderedNode('5') as HTMLElement).getByRole('img', {
                name: `${HOT_OPS_TITLE}: rank 1`,
            });
            expect(slowest).toHaveTextContent('1');
            expect(slowest).toHaveAttribute('title', `${HOT_OPS_TITLE}: rank 1`);
        });

        // Twelve ops, so Top 10 leaves out the two fastest.
        const TWELVE_OPERATIONS = Array.from({ length: 12 }, (_, index) =>
            operation(index + 1, `op_${index + 1}`, index < 11 ? [index + 2] : []),
        );
        const TWELVE_PERF_ROWS = TWELVE_OPERATIONS.map((op) => ({ id: op.id, device_time: op.id * 10 }));

        it("follows the list's Top N", () => {
            renderGraph(TWELVE_OPERATIONS, TWELVE_PERF_ROWS);
            enableHotOpsMarking();
            expect(hotRankOf('1')).toBeUndefined();
            expect(hotRankOf('3')).toBe(10);

            fireEvent.click(listControl('Top 25'));

            expect(hotRankOf('1')).toBe(12);
        });

        it('drops a badge the list stops showing from a node the overlay restyles', () => {
            // A restyled node is cached with its chips, so the shrink has to replace that data.
            renderGraph(TWELVE_OPERATIONS, TWELVE_PERF_ROWS);
            enableOverlay();
            fireEvent.click(hotOpsSwitch());
            fireEvent.click(listControl('Top 25'));
            fireEvent.click(markSwitch());
            expect(hotRankOf('1')).toBe(12);

            fireEvent.click(listControl('Top 10'));

            expect(hotRankOf('1')).toBeUndefined();
            expect(hotRankBadges()).not.toContain('12');
        });

        it("follows 'Hide ops without perf data'", () => {
            renderGraph(
                OPERATION_LIST,
                PERF_ROWS.filter((row) => row.id !== 5),
            );
            enableHotOpsMarking();
            expect(hotRankOf('5')).toBeUndefined();

            fireEvent.click(listControl('Hide ops without perf data'));

            expect(hotRankOf('5')).toBeNull();
            expect(hotRankBadges()).toContain(HOT_OPS_NO_RANK_LABEL);
        });

        it('does not relayout to mark or unmark', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            runBuild.mockClear();

            fireEvent.click(markSwitch());
            fireEvent.click(markSwitch());

            expect(runBuild).not.toHaveBeenCalled();
            expect(hotRankBadges()).toEqual([]);
        });

        it('leaves the graph alone when the list is only re-sorted', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            enableHotOpsMarking();
            const renders = flowRenders.length;

            fireEvent.click(listControl('By ID'));

            expect(flowRenders.length).toBe(renders);
        });

        it.each<[string, () => void]>([
            ['how many rows it shows', () => fireEvent.click(listControl('Top 25'))],
            ['whether ops without perf data show', () => fireEvent.click(listControl('Hide ops without perf data'))],
            ['its order', () => fireEvent.click(listControl('By ID'))],
        ])('leaves the graph alone for a change to %s while marking is off', (_, change) => {
            // Op 5 has no perf row, so the hide checkbox is offered.
            renderGraph(
                OPERATION_LIST,
                PERF_ROWS.filter((row) => row.id !== 5),
            );
            fireEvent.click(hotOpsSwitch());
            const renders = flowRenders.length;

            change();

            expect(flowRenders.length).toBe(renders);
        });

        it('re-ranks the badges when the perf rows change under the same graph', () => {
            // Same nodes, new ranks: op 5 gains a row and pushes every other op down one.
            const { rerender } = renderGraph(
                OPERATION_LIST,
                PERF_ROWS.filter((row) => row.id !== 5),
            );
            enableHotOpsMarking();
            expect(hotRankOf('4')).toBe(1);
            const before = nodeById(lastFlowRender().nodes, '4');

            rerender(graphElement(OPERATION_LIST, PERF_ROWS));

            expect(hotRankOf('5')).toBe(1);
            expect(hotRankOf('4')).toBe(2);
            // A new object, or React Flow's memoised node would keep drawing the old rank.
            expect(nodeById(lastFlowRender().nodes, '4')).not.toBe(before);
        });

        it('takes the badges off with the list', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            enableHotOpsMarking();

            fireEvent.click(hotOpsSwitch());

            expect(hotRankOf('5')).toBeUndefined();
            expect(hotRankBadges()).toEqual([]);
        });

        it('badges an expanded op on its box and leaves its device operations to it', () => {
            renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
            enableHotOpsMarking();

            // Device operations carry their op's id, so only the index keeps them unbadged.
            rebuildWith(BRANCHING_OPERATION_LIST, [deviceSubgraphFor(3, 1)]);

            expect(hotRankOf('3')).toBe(1);
            expect(hotRankOf(getDeviceNodeId(3, 1))).toBeUndefined();
            expect(hotRankOf(getDeviceNodeId(3, 2))).toBeUndefined();
            // One badge per op, the expanded one's on its box.
            expect(hotRankBadges().sort()).toEqual(['1', '2', '3', '4']);
        });

        it('keeps marked nodes byte-for-byte across a drag frame', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            enableHotOpsMarking();
            const before = lastFlowRender().nodes;
            expect(hotRankOf('5')).toBe(1);

            act(() => {
                harness.setNodes?.((previous) =>
                    previous.map((node) => (node.id === '1' ? { ...node, position: { x: 5, y: 5 } } : node)),
                );
            });

            const after = lastFlowRender().nodes;
            expect(after).not.toBe(before);
            expect(nodeById(after, '5')).toBe(nodeById(before, '5'));
        });

        it("keeps a marked node's data through a restyle, so its component need not re-render", () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            enableHotOpsMarking();
            const { data } = nodeById(lastFlowRender().nodes, '5');

            enableOverlay();

            const restyled = nodeById(lastFlowRender().nodes, '5');
            expect(perfScaleOf(restyled)).toBeDefined();
            expect(restyled.data).toBe(data);
        });

        it('stacks with the selection ring and the critical path', () => {
            renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
            enableCriticalPath();
            enableHotOpsMarking();

            fireEvent.click(slowestRow('3 slow_c'));

            const node = nodeById(lastFlowRender().nodes, '3');
            expect(hasClass(node, 'op-graph-node-selected')).toBe(true);
            expect(hasClass(node, 'op-graph-node-critical-path')).toBe(true);
            expect(node.data.hotRank).toBe(1);
        });
    });

    // A build slow enough to show the spinner must not remount the list, or its scroll is lost. #2088
    describe('through a build', () => {
        const hotOpsSection = () => screen.getByRole('region', { name: 'Slowest operations' });
        const hotOpsList = () => document.querySelector('.op-graph-hot-ops-list');

        const finishBuild = () => replyWith(harness.sourceOperations ?? sourceFor(OPERATION_LIST));

        it('keeps the same list on screen, so its scroll survives', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            const list = hotOpsList() as HTMLElement;
            list.scrollTop = 120;

            startBuild();
            expect(hotOpsList()).toBe(list);
            expect(listedIds()).toEqual([5, 4, 3, 2, 1]);

            finishBuild();
            expect(hotOpsList()).toBe(list);
            expect(list.scrollTop).toBe(120);
        });

        it('keeps naming the ops a narrower range is about to drop', () => {
            const { rerender } = renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            startBuild();

            rerender(graphElement(OPERATION_LIST.slice(0, 3), PERF_ROWS));

            // Ops 4 and 5 stay on screen, and in the list, until the narrower graph lands.
            expect(slowestRow('5 softmax_e')).toBeInTheDocument();
            expect(slowestRow('4 relu_d')).toBeInTheDocument();

            finishBuild();
            expect(listedIds()).toEqual([3, 2, 1]);
        });

        it('names the rows from the latest range once two changes land as one build', () => {
            // Only the newest reply is accepted, so the names it is shown with are the latest too.
            const { rerender } = renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            startBuild();
            const renderRange = (operations: GraphFixtureOperation[]) => rerender(graphElement(operations, PERF_ROWS));

            renderRange(OPERATION_LIST.slice(0, 3));
            // The second list renames op 4, so only the latest names can name its row.
            renderRange(OPERATION_LIST.slice(0, 4).map((op) => (op.id === 4 ? { ...op, name: 'relu_v2' } : op)));
            finishBuild();

            expect(listedIds()).toEqual([4, 3, 2, 1]);
            expect(slowestRow('4 relu_v2')).toBeInTheDocument();
        });

        it('names the open details from the drawn graph until the rebuild lands', () => {
            // The details stay open for the spinner's delay, while the live names have already changed.
            const { rerender } = renderGraph(OPERATION_LIST, PERF_ROWS);
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '3'));
            });
            const relationLabels = () =>
                Array.from(document.querySelectorAll('.op-graph-panel-group-label'), (label) => label.textContent);
            expect(relationLabels()).toContain('4 relu_d');

            rerender(
                graphElement(
                    OPERATION_LIST.map((op) => (op.id === 4 ? { ...op, name: 'relu_v2' } : op)),
                    PERF_ROWS,
                ),
            );
            expect(relationLabels()).toContain('4 relu_d');

            finishBuild();
            expect(relationLabels()).toContain('4 relu_v2');
        });

        it('names the ops a wider range brings in once their graph lands', () => {
            const { rerender } = renderGraph(OPERATION_LIST.slice(0, 3), PERF_ROWS);
            fireEvent.click(hotOpsSwitch());

            rerender(graphElement(OPERATION_LIST, PERF_ROWS));
            expect(listedIds()).not.toContain(5);
            finishBuild();

            expect(slowestRow('5 softmax_e')).toBeInTheDocument();
        });

        it('starts inert when it mounts while the graph builds', () => {
            // Perf data becoming ready mid-build turns the list on; the toolbar switch can't.
            renderGraph(OPERATION_LIST, PERF_ROWS);
            startBuild();

            act(() => {
                getDefaultStore().set(isHotOpsEnabledAtom, true);
            });

            expect(hotOpsSection()).toHaveAttribute('inert');
        });

        it('leaves a list shown alone unstretched for the build', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());

            startBuild();
            expect(sideColumn()).not.toHaveClass(SIDE_STRETCHED_CLASS);

            finishBuild();
            expect(sideColumn()).not.toHaveClass(SIDE_STRETCHED_CLASS);
        });

        it('lets the column go when the build drops the selected op', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            const list = hotOpsList();
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '1'));
            });
            startBuild();

            // The rebuilt graph no longer holds op 1.
            replyWith(sourceFor(OPERATION_LIST.slice(1)));

            expect(hotOpsList()).toBe(list);
            expect(sideColumn()).not.toHaveClass(SIDE_STRETCHED_CLASS);
            expect(hotOpsSection()).not.toHaveAttribute('inert');
            expect(document.querySelector('.op-graph-hot-ops [aria-current]')).toBeNull();
        });

        it('marks the list inert until the build is done', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            expect(hotOpsSection()).not.toHaveAttribute('inert');

            startBuild();
            expect(hotOpsSection()).toHaveAttribute('inert');

            finishBuild();
            expect(hotOpsSection()).not.toHaveAttribute('inert');
        });

        it('holds the column down the pane while the details are closed for it', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            fireEvent.click(slowestRow('3 matmul_c'));

            startBuild();
            expect(screen.queryByRole('heading', { name: '3 matmul_c' })).toBeNull();
            expect(sideColumn()).toHaveClass(SIDE_STRETCHED_CLASS);

            finishBuild();
            expect(screen.getByRole('heading', { name: '3 matmul_c' })).toBeInTheDocument();
            expect(sideColumn()).toHaveClass(SIDE_STRETCHED_CLASS);
            expect(slowestRow('3 matmul_c')).toHaveAttribute('aria-current', 'true');
        });

        it('still drops the details alone for a build, as before', () => {
            renderGraph(OPERATION_LIST, PERF_ROWS);
            emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

            startBuild();

            expect(sideColumn()).toBeNull();
        });

        describe('keyboard focus (#2142)', () => {
            beforeEach(ignoreFocusOnUnfocusable);

            // The list open, a row focused, and a build past the spinner delay that has taken focus off it.
            const focusRowThroughBuild = (title: string) => {
                renderGraph(OPERATION_LIST, PERF_ROWS);
                fireEvent.click(hotOpsSwitch());
                slowestRow(title).focus();
                startBuild();
                dropFocusFromUnfocusable();
            };

            it('puts focus back on the focused row once the build lands', () => {
                focusRowThroughBuild('3 matmul_c');
                expect(document.body).toHaveFocus();

                finishBuild();
                expect(slowestRow('3 matmul_c')).toHaveFocus();
            });

            it('puts focus back on the row when the build ends without a graph', () => {
                focusRowThroughBuild('3 matmul_c');

                // A failed build, or a reply for a superseded report, ends the build with no graph.
                act(() => {
                    harness.setIsBuilding?.(false);
                });

                expect(slowestRow('3 matmul_c')).toHaveFocus();
            });

            it("moves focus to the row that takes the focused row's place when the build drops its op", () => {
                // Slowest first, so op 1 is the last row.
                focusRowThroughBuild('1 matmul_a');

                replyWith(sourceFor(OPERATION_LIST.slice(1)));

                expect(listedIds()).toEqual([5, 4, 3, 2]);
                expect(slowestRow('2 add_b')).toHaveFocus();
            });
        });
    });
});

// With nothing selected and the list off, no column is mounted until the selection opens the details. #2137
describe('OperationGraphReactFlow selection with no side column open', () => {
    it('clears the details for a node clicked on the graph', () => {
        renderWithNodeInColumnBand('3');

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });

        expectPannedClearOfDetails();
    });

    it('clears the details for a node selected from the keyboard', () => {
        renderWithNodeInColumnBand('3');

        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

        expectPannedClearOfDetails();
    });

    it('clears the details for the operation the toolbar steps to', () => {
        // With nothing selected, Next goes to the first operation.
        renderWithNodeInColumnBand('1');

        fireEvent.click(screen.getByLabelText('Go to next operation 1'));

        expectPannedClearOfDetails();
    });

    it('clears the details for a node selected again after they were closed', () => {
        renderWithNodeInColumnBand('3');
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);
        setViewport.mockClear();
        act(() => {
            harness.onPaneClick?.();
        });
        expect(sideColumn()).toBeNull();
        expect(setViewport).not.toHaveBeenCalled();

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });

        expectPannedClearOfDetails();
    });

    it('clears the details for an operation the URL names', () => {
        const { rerender } = renderWithNodeInColumnBand('3');

        rerender(graphElement(OPERATION_LIST, undefined, 3));

        expectPannedClearOfDetails();
    });

    describe('framing on entry', () => {
        // Five sources side by side over one join: the graph fits the pane, so entry frames all of it. The
        // builder lays op 1, the first node, at the top right and op 5 at the left.
        const FANNED_IN = [
            ...[1, 2, 3, 4, 5].map((id) => operation(id, `source_${id}`, [6])),
            operation(6, 'join_f', []),
        ];
        const frameWithoutColumn = () => {
            const { nodes } = buildOpGraph(sourceFor(FANNED_IN), { hideDeallocate: true, deviceSubgraphs: [] });
            const graph = boundsOfNodes(nodes, absolutePositionsOf(nodes)) as GraphBounds;
            return entryViewport(graph, graph, PANE, TOOLBAR_HEIGHT);
        };

        it('pans the operation the URL names out from under the details, by no more than it needs', () => {
            const unshifted = frameWithoutColumn();
            renderGraph(FANNED_IN, undefined, 1);
            expect(paneRightEdge('1', unshifted)).toBeGreaterThan(PANE.width - SIDE_WIDTH);

            expect(sideColumn()).toHaveClass(SIDE_STRETCHED_CLASS);
            expect(setViewport).toHaveBeenCalledTimes(1);
            expect(firstPan()).toMatchObject({ y: unshifted.y, zoom: unshifted.zoom });
            expect(paneRightEdge('1', firstPan())).toBeCloseTo(PANE.width - SIDE_WIDTH - REVEAL_MARGIN_PX);
        });

        it('leaves the frame alone for a named operation already clear of the details', () => {
            renderGraph(FANNED_IN, undefined, 5);

            expect(setViewport).toHaveBeenCalledTimes(1);
            expect(firstPan()).toEqual(frameWithoutColumn());
        });

        it('leaves the frame alone when no operation is named, though the list covers the first', () => {
            getDefaultStore().set(isHotOpsEnabledAtom, true);
            const unshifted = frameWithoutColumn();
            renderGraph(FANNED_IN, perfRowsFor(FANNED_IN));
            expect(sideColumn()).not.toHaveClass(SIDE_STRETCHED_CLASS);
            expect(paneRightEdge('1', unshifted)).toBeGreaterThan(PANE.width - SIDE_WIDTH);

            expect(setViewport).toHaveBeenCalledTimes(1);
            expect(firstPan()).toEqual(unshifted);
        });

        it('frames the latest operation the URL names when it changes before the first build lands', () => {
            const unshifted = frameWithoutColumn();
            const { rerender } = render(graphElement(FANNED_IN, undefined, 5));
            rerender(graphElement(FANNED_IN, undefined, 1));

            replyWith(harness.sourceOperations ?? sourceFor(FANNED_IN));

            expect(setViewport).toHaveBeenCalledTimes(1);
            expect(firstPan()).toMatchObject({ y: unshifted.y, zoom: unshifted.zoom });
            expect(paneRightEdge('1', firstPan())).toBeCloseTo(PANE.width - SIDE_WIDTH - REVEAL_MARGIN_PX);
        });
    });

    describe('a selection made and cleared in one batch', () => {
        // Off the pane, so a pan left over for op 5 would show as a call.
        const selectFiveAndClear = () => {
            absolutePositionById.set('5', { x: 3000, y: 800 });
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '5'));
                harness.onPaneClick?.();
            });
        };

        it('leaves no pan behind when it replaces a selection', () => {
            renderWithNodeInColumnBand('1');
            emitNodeChanges([{ type: 'select', id: '3', selected: true }]);
            setViewport.mockClear();

            selectFiveAndClear();
            expect(setViewport).not.toHaveBeenCalled();
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '1'));
            });

            expectPannedClearOfDetails();
        });

        it('leaves no pan behind for a rebuild to spend', () => {
            renderWithNodeInColumnBand('1');

            selectFiveAndClear();
            replyWith(harness.sourceOperations ?? sourceFor(OPERATION_LIST));

            expect(setViewport).not.toHaveBeenCalled();
        });
    });

    it('pans once for a selection made while a build is pending, before its spinner shows', () => {
        renderWithNodeInColumnBand('3');
        runBuild.mockClear();
        fireEvent.click(screen.getByLabelText('Hide deallocate ops'));
        expect(runBuild).toHaveBeenCalledTimes(1);

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });
        replyWith(harness.sourceOperations ?? sourceFor(OPERATION_LIST));

        expectPannedClearOfDetails();
    });

    it('still pans when the selected operation is clicked again', () => {
        // The selection doesn't change, so no commit follows to carry the pan.
        renderWithNodeInColumnBand('3');
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);
        setViewport.mockClear();
        runBuild.mockClear();

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });

        expectPannedClearOfDetails();
        expect(runBuild).not.toHaveBeenCalled();
    });

    it('pans once per selection, not again on a rebuild', () => {
        renderWithNodeInColumnBand('3');
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);
        setViewport.mockClear();

        replyWith(harness.sourceOperations ?? sourceFor(OPERATION_LIST));

        expect(setViewport).not.toHaveBeenCalled();
    });
});

describe('OperationGraphReactFlow perf overlay chrome', () => {
    const legend = () => screen.queryByLabelText('Perf overlay legend');
    const hoverChip = () => document.querySelector<HTMLElement>('.op-graph-perf-hover');

    it('mounts the legend with the linked ops bounds', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        expect(legend()).toBeNull();

        enableOverlay();

        // Bounds come from the aggregate; a legend fed constants would read the
        // same for every report.
        expect(legend()).toHaveTextContent(formatDuration(10_000));
        expect(legend()).toHaveTextContent(formatDuration(50_000));
    });

    it('attaches the hover handler only while the overlay is on', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);

        expect(harness.onNodeMouseEnter).toBeUndefined();

        enableOverlay();

        expect(harness.onNodeMouseEnter).toBeInstanceOf(Function);
    });

    it('shows the hovered op its duration and rank', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();

        hoverNode('5');

        expect(hoverChip()).toHaveTextContent(`${formatDuration(50_000)} · #1 of 5`);
    });

    it('clears the hover when the pointer leaves', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();
        hoverNode('5');

        act(() => {
            harness.onNodeMouseLeave?.();
        });

        expect(hoverChip()).toBeNull();
    });

    it('drops a hover the overlay left behind when it is switched off', () => {
        // Otherwise it returns, at a stale position, the next time it goes on.
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableOverlay();
        hoverNode('5');

        fireEvent.click(overlaySwitch());
        enableOverlay();

        expect(hoverChip()).toBeNull();
    });

    it('returns the nodes to the builder objects when the overlay goes off', () => {
        // The identity contract has to survive the round trip, not just the on state.
        renderGraph(OPERATION_LIST, PERF_ROWS);
        const beforeOverlay = lastFlowRender().nodes;
        enableOverlay();
        expect(perfScaleOf(nodeById(lastFlowRender().nodes, '4'))).toBeDefined();

        fireEvent.click(overlaySwitch());

        expect(nodeById(lastFlowRender().nodes, '4')).toBe(nodeById(beforeOverlay, '4'));
    });
});

// Same behaviour as the overlay above, reached differently: intent records the
// reports it was switched on for, so a swap makes it inert immediately and the
// view then clears it. Both halves are worth holding — the first is what keeps a
// stale path off the screen, the second is what stops a swap back reviving it.
// #1613
describe('OperationGraphReactFlow critical path report scope', () => {
    const reportFolder = (name: string) => ({ path: `/reports/${name}`, reportName: name }) as ReportFolder;

    const setReport = (atom: typeof activeProfilerReportAtom, report: ReportFolder | null) => {
        act(() => {
            getDefaultStore().set(atom, report);
        });
    };

    // The switch turning off is the intent; what matters on screen is that the drawing
    // goes with it — the lit nodes, the lit edges and the annotation that sums them.
    // Asserted per report kind because they reach the same clear by different routes.
    const expectNoPathDrawn = () => {
        const { nodes, edges } = lastFlowRender();
        expect(nodes.some((node) => hasClass(node, 'op-graph-node-critical-path'))).toBe(false);
        expect(edges.some((edge) => hasClass(edge, 'op-graph-edge-critical-path'))).toBe(false);
        expect(screen.queryByText(/Critical path/)).toBeNull();
    };

    it('drops the highlight when the performance report changes', () => {
        // The weights come from that report, so a stale path is a wrong path drawn
        // with full confidence.
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableCriticalPath();
        expect(criticalPathSwitch().checked).toBe(true);

        setReport(activePerformanceReportAtom, reportFolder('resnet50-perf'));

        expect(criticalPathSwitch().checked).toBe(false);
        expectNoPathDrawn();
    });

    it('drops the highlight when the profiler report changes', () => {
        renderGraph(OPERATION_LIST, PERF_ROWS);
        enableCriticalPath();

        setReport(activeProfilerReportAtom, reportFolder('resnet50'));

        expect(criticalPathSwitch().checked).toBe(false);
        expectNoPathDrawn();
    });

    it('does not re-enable itself when a report is swapped back', () => {
        // Scoping alone would leave the intent sitting there, matching again on
        // return; the switch has to come back off, like the overlay's.
        const first = reportFolder('resnet50');
        renderGraph(OPERATION_LIST, PERF_ROWS);
        setReport(activeProfilerReportAtom, first);
        enableCriticalPath();
        setReport(activeProfilerReportAtom, reportFolder('bert'));
        expect(criticalPathSwitch().checked).toBe(false);

        setReport(activeProfilerReportAtom, first);

        expect(criticalPathSwitch().checked).toBe(false);
    });

    it('leaves the highlight alone while the reports hold still', () => {
        const report = reportFolder('resnet50');
        renderGraph(OPERATION_LIST, PERF_ROWS);
        setReport(activeProfilerReportAtom, report);
        enableCriticalPath();
        setReport(activeProfilerReportAtom, reportFolder('resnet50'));

        // A rebuilt-but-equivalent `ReportFolder` is the same scope: the atom holds
        // paths, not object identity.
        expect(criticalPathSwitch().checked).toBe(true);
    });

    it('ignores intent recorded against a report that is no longer loaded', () => {
        act(() => {
            getDefaultStore().set(criticalPathScopeAtom, { profiler: '/reports/other', performance: null });
        });

        renderGraph(OPERATION_LIST, PERF_ROWS);

        expect(criticalPathSwitch().checked).toBe(false);
    });
});

// What the switch actually puts on screen. The stylesheet specs assert the cascade
// these classes feed; without the assertions here nothing said the classes reach
// React Flow at all, so deleting the three class pushes and the annotation left
// the suite green. #1613
describe('OperationGraphReactFlow critical path rendering', () => {
    it('marks the ops on the path and leaves the branch beside it alone', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);

        enableCriticalPath();

        const { nodes } = lastFlowRender();
        expect(hasClass(nodeById(nodes, '3'), 'op-graph-node-critical-path')).toBe(true);
        expect(hasClass(nodeById(nodes, '4'), 'op-graph-node-critical-path')).toBe(true);
        expect(hasClass(nodeById(nodes, '2'), 'op-graph-node-critical-path')).toBe(false);
    });

    it('marks the edges the path traverses and not the ones it skips', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);

        enableCriticalPath();

        const { edges } = lastFlowRender();
        expect(hasClass(edgeBetween(edges, '1', '3'), 'op-graph-edge-critical-path')).toBe(true);
        expect(hasClass(edgeBetween(edges, '3', '4'), 'op-graph-edge-critical-path')).toBe(true);
        expect(hasClass(edgeBetween(edges, '1', '2'), 'op-graph-edge-critical-path')).toBe(false);
        expect(hasClass(edgeBetween(edges, '2', '4'), 'op-graph-edge-critical-path')).toBe(false);
    });

    it('flags the container so the stylesheet can dim what is off the path', () => {
        const { container } = renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        expect(container.querySelector('.op-graph-critical-path')).toBeNull();

        enableCriticalPath();

        expect(container.querySelector('.op-graph-critical-path')).not.toBeNull();
    });

    it('summarises the path it drew', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        expect(screen.queryByLabelText('Critical path summary')).toBeNull();

        enableCriticalPath();

        // Three of the four ops, and the total excludes the branch that lost.
        // `device_time` is microseconds, so the 120 on the path is 120_000ns here.
        const summary = screen.getByLabelText('Critical path summary').textContent ?? '';
        expect(summary).toContain('3 ops');
        expect(summary).toContain(formatDuration(120_000));
        // 120 of the 125 total across the four linked ops.
        expect(summary).toContain('96.0% of total kernel duration');
    });

    it('takes every mark back off when switched off', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableCriticalPath();

        fireEvent.click(criticalPathSwitch());

        const { nodes, edges } = lastFlowRender();
        expect(nodes.some((node) => hasClass(node, 'op-graph-node-critical-path'))).toBe(false);
        expect(edges.some((edge) => hasClass(edge, 'op-graph-edge-critical-path'))).toBe(false);
        expect(screen.queryByLabelText('Critical path summary')).toBeNull();
    });

    it('re-creates only the edges on the path, and keeps their shared arrowhead', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        const before = lastFlowRender().edges;

        enableCriticalPath();

        const after = lastFlowRender().edges;
        expect(edgeBetween(after, '1', '3')).not.toBe(edgeBetween(before, '1', '3'));
        expect(edgeBetween(after, '3', '4')).not.toBe(edgeBetween(before, '3', '4'));
        expect(edgeBetween(after, '1', '2')).toBe(edgeBetween(before, '1', '2'));
        expect(edgeBetween(after, '2', '4')).toBe(edgeBetween(before, '2', '4'));
        // A per-edge marker would mean a fresh object per path edge on each toggle; the stylesheet drops it instead. #1902
        expect(edgeBetween(after, '1', '3').markerEnd).toBe(edgeBetween(before, '1', '3').markerEnd);
        expect(edgeBetween(after, '3', '4').markerEnd).toBe(edgeBetween(before, '3', '4').markerEnd);
    });

    it('does not retraverse the graph when React Flow replaces the edge array', () => {
        // Selecting an edge hands back a fresh array through `applyEdgeChanges`,
        // which cannot change the path — so keying the traversal on that state
        // paid O(V+E) plus a re-map of every edge on each edge click.
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableCriticalPath();
        expect(vi.mocked(findCriticalPath)).toHaveBeenCalled();
        vi.mocked(findCriticalPath).mockClear();

        act(() => {
            harness.setEdges?.((previous) => previous.map((edge) => ({ ...edge, selected: true })));
        });

        expect(vi.mocked(findCriticalPath)).not.toHaveBeenCalled();
        // Still drawn: the point is that the answer was reused, not dropped.
        expect(hasClass(edgeBetween(lastFlowRender().edges, '1', '3'), 'op-graph-edge-critical-path')).toBe(true);
    });
});

describe('OperationGraphReactFlow dim unrelated edges', () => {
    it('flags the container so the stylesheet can dim edges off the selection', () => {
        const { container } = renderGraph();
        // Dimming is relative to a selection, and entering the graph selects nothing,
        // so the switch alone cannot raise the flag. #2007
        fireEvent.click(screen.getByLabelText('Dim unrelated edges'));
        expect(container.querySelector('.op-graph-dim-unrelated-edges')).toBeNull();

        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

        expect(container.querySelector('.op-graph-dim-unrelated-edges')).not.toBeNull();
    });

    it('drops the flag when nothing is selected', () => {
        const { container } = renderGraph();
        fireEvent.click(screen.getByLabelText('Dim unrelated edges'));
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);
        expect(container.querySelector('.op-graph-dim-unrelated-edges')).not.toBeNull();

        act(() => {
            harness.onPaneClick?.();
        });

        expect(container.querySelector('.op-graph-dim-unrelated-edges')).toBeNull();
    });
});

// Expanding an operation adds nodes to the same flat array React Flow renders, so
// every feature that walks that array — the perf overlay, the critical path, the
// filter, the neighbour highlight — sees device operations unless it is told not
// to. `nodeIndex` is that telling, and these are the four ways it shows.
describe('OperationGraphReactFlow device operation expansion', () => {
    // Op 3 is the slow op on the winning branch, so absorbing its children as
    // zero-weight operations, or losing an edge to a re-targeted endpoint, both
    // change the answer here rather than only the picture.
    const expandOperationThree = () => rebuildWith(BRANCHING_OPERATION_LIST, [deviceSubgraphFor(3, 1)]);

    it('rebuilds from a click on the expander and collapses on the second', () => {
        const names = ['AlphaDeviceOperation', 'BetaDeviceOperation', 'GammaDeviceOperation'];
        const operations = OPERATION_LIST.map((op) => (op.id === 3 ? withDeviceOperations(op, names) : op));
        renderGraph(operations);
        runBuild.mockClear();

        fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));

        const expandedOptions = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        expect(expandedOptions.deviceSubgraphs).toHaveLength(1);
        expect(expandedOptions.deviceSubgraphs[0].operationId).toBe(3);
        expect(expandedOptions.deviceSubgraphs[0].nodes).toHaveLength(3);

        act(() => {
            harness.onBuilt?.(
                buildOpGraph(sourceFor(operations), {
                    hideDeallocate: true,
                    deviceSubgraphs: expandedOptions.deviceSubgraphs,
                }),
            );
        });

        // The chip now sits in the expanded node's header, a different component.
        const hideChip = screen.getByRole('button', { name: 'Hide device operations' });
        expect(hideChip.querySelector('[data-icon]')).toHaveAttribute('data-icon', IconNames.CUBE_REMOVE);

        runBuild.mockClear();
        fireEvent.click(hideChip);
        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(expect.objectContaining({ deviceSubgraphs: [] }));
    });

    describe('keyboard focus', () => {
        const NAMES = ['AlphaDeviceOperation', 'BetaDeviceOperation', 'GammaDeviceOperation'];
        const OPERATIONS = OPERATION_LIST.map((op) => (op.id === 3 ? withDeviceOperations(op, NAMES) : op));

        const lastRequested = () => runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;

        const deliverRequested = (operations = OPERATIONS) => {
            replyWith(sourceFor(operations), lastRequested().deviceSubgraphs);
        };

        it('moves to the chip on the rebuilt node as the operation opens and closes', () => {
            // The node changes type both ways, so the chip that had focus unmounts with it.
            renderGraph(OPERATIONS);

            pressEnterOn(screen.getByRole('button', { name: 'Show 3 device operations' }));
            deliverRequested();
            nextFrame();
            expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Hide device operations' }));

            pressEnterOn(screen.getByRole('button', { name: 'Hide device operations' }));
            deliverRequested();
            nextFrame();
            expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Show 3 device operations' }));
        });

        it('stays where a pointer click left it', () => {
            renderGraph(OPERATIONS);

            clickWithPointer(screen.getByRole('button', { name: 'Show 3 device operations' }));
            deliverRequested();
            nextFrame();

            expect(document.activeElement).toBe(document.body);
        });

        it('is not pulled back from where the reader moved it during the build', () => {
            renderGraph(OPERATIONS);

            pressEnterOn(screen.getByRole('button', { name: 'Show 3 device operations' }));
            const filter = screen.getByPlaceholderText('ID or name (substring)');
            filter.focus();
            deliverRequested();
            nextFrame();

            expect(document.activeElement).toBe(filter);
        });

        it('follows the last toggle, so a pointer click after a key leaves focus alone', () => {
            const BOTH_EXPANDABLE = OPERATION_LIST.map((op) =>
                op.id === 1 || op.id === 3 ? withDeviceOperations(op, NAMES) : op,
            );
            renderGraph(BOTH_EXPANDABLE);

            pressEnterOn(within(renderedNode('1')!).getByRole('button', { name: 'Show 3 device operations' }));
            clickWithPointer(within(renderedNode('3')!).getByRole('button', { name: 'Show 3 device operations' }));
            deliverRequested(BOTH_EXPANDABLE);
            nextFrame();

            expect(
                within(renderedNode('1')!).getByRole('button', { name: 'Hide device operations' }),
            ).toBeInTheDocument();
            expect(document.activeElement).toBe(document.body);
        });

        it('is dropped when the report changes before the build lands', () => {
            renderGraph(OPERATIONS);

            pressEnterOn(screen.getByRole('button', { name: 'Show 3 device operations' }));
            const opened = lastRequested();
            act(() => {
                getDefaultStore().set(activeProfilerReportAtom, { path: '/reports/second' } as ReportFolder);
            });
            replyWith(sourceFor(OPERATIONS), opened.deviceSubgraphs);
            nextFrame();

            expect(screen.getByRole('button', { name: 'Hide device operations' })).toBeInTheDocument();
            expect(document.activeElement).toBe(document.body);
        });

        it('does nothing once the graph has unmounted', () => {
            const { unmount } = renderGraph(OPERATIONS);

            pressEnterOn(screen.getByRole('button', { name: 'Show 3 device operations' }));
            deliverRequested();
            unmount();

            expect(() => nextFrame()).not.toThrow();
            expect(document.activeElement).toBe(document.body);
        });
    });

    it('does not count device operations as operations on the path', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableCriticalPath();
        const collapsed = screen.getByLabelText('Critical path summary').textContent ?? '';

        expandOperationThree();

        expect(screen.getByLabelText('Critical path summary').textContent).toBe(collapsed);
        expect(collapsed).toContain('3 ops');
        expect(collapsed).toContain(formatDuration(120_000));
    });

    it('keeps the path running through an operation whose edges moved inside it', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableCriticalPath();

        expandOperationThree();

        const { nodes, edges } = lastFlowRender();
        expect(hasClass(nodeById(nodes, '3'), 'op-graph-node-critical-path')).toBe(true);
        expect(hasClass(edgeJoining(edges, 1, 3), 'op-graph-edge-critical-path')).toBe(true);
        expect(hasClass(edgeJoining(edges, 3, 4), 'op-graph-edge-critical-path')).toBe(true);
        // The edge did move: it now lands on the device operation that consumes
        // the tensor, which is why the marks above cannot be found by endpoint.
        expect(edgeJoining(edges, 1, 3).target).toBe(getDeviceNodeId(3, 1));
    });

    it('leaves the device operations off the path it draws', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableCriticalPath();

        expandOperationThree();

        const { nodes, edges } = lastFlowRender();
        expect(hasClass(nodeById(nodes, getDeviceNodeId(3, 1)), 'op-graph-node-critical-path')).toBe(false);
        expect(
            hasClass(edgeBetween(edges, getDeviceNodeId(3, 1), getDeviceNodeId(3, 2)), 'op-graph-edge-critical-path'),
        ).toBe(false);
    });

    it('draws no perf bar on a device operation', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        enableOverlay();

        expandOperationThree();

        const { nodes } = lastFlowRender();
        // The operation keeps the duration; there is nothing to attribute to the
        // frames inside it, and a bar at the default scale would read as "fast".
        expect(perfScaleOf(nodeById(nodes, '3'))).toBeDefined();
        expect(perfScaleOf(nodeById(nodes, getDeviceNodeId(3, 1)))).toBeUndefined();
        expect(perfColorOf(nodeById(nodes, getDeviceNodeId(3, 1)))).toBeUndefined();
    });

    it('does not let a device operation match the filter', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        expandOperationThree();

        // Both device operations inside op 3 are named `matmul_*`, so a counter
        // fed from the rendered nodes would read four.
        typeFilter('matmul');

        expect(screen.queryByText('no matches')).not.toBeNull();
    });

    it('keeps the device operations lit when the operation holding them matches', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        expandOperationThree();

        typeFilter('slow_c');

        // React Flow renders children as siblings, so a child left out of the
        // match set dims inside a lit parent and reads as a rendering fault.
        const { nodes } = lastFlowRender();
        expect(hasClass(nodeById(nodes, '3'), 'op-graph-node-match')).toBe(true);
        expect(hasClass(nodeById(nodes, getDeviceNodeId(3, 1)), 'op-graph-node-match')).toBe(true);
        expect(hasClass(nodeById(nodes, '2'), 'op-graph-node-match')).toBe(false);
    });

    it('highlights the expanded operation as the neighbour, not the device operation', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        expandOperationThree();

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '1'));
        });

        const { nodes } = lastFlowRender();
        expect(hasClass(nodeById(nodes, '3'), 'op-graph-node-output')).toBe(true);
        expect(hasClass(nodeById(nodes, getDeviceNodeId(3, 1)), 'op-graph-node-output')).toBe(false);
    });

    it('answers about the operation when a device operation is clicked', () => {
        renderGraph(BRANCHING_OPERATION_LIST, BRANCHING_PERF_ROWS);
        expandOperationThree();

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, getDeviceNodeId(3, 2)));
        });

        // A frame has no report of its own, so the click selects the operation
        // holding it rather than selecting nothing.
        expect(hasClass(nodeById(lastFlowRender().nodes, '3'), 'op-graph-node-selected')).toBe(true);
    });
});

describe('OperationGraphReactFlow repeat blocks', () => {
    // prefix → (layer_a → layer_b) × 2 → suffix. Two instances of one pattern.
    const REPEAT_OPERATION_LIST: GraphFixtureOperation[] = [
        operation(1, 'prefix', [2]),
        operation(2, 'layer_a', [3]),
        operation(3, 'layer_b', [4]),
        operation(4, 'layer_a', [5]),
        operation(5, 'layer_b', [6]),
        operation(6, 'suffix', []),
    ];

    const FIRST_BLOCK_ID = 'block:2';
    const SECOND_BLOCK_ID = 'block:4';

    const deliver = (operations: GraphFixtureOperation[], options: Partial<OpGraphBuildOptions> = {}) => {
        act(() => {
            harness.onBuilt?.(
                buildOpGraph(harness.sourceOperations ?? sourceFor(operations), {
                    hideDeallocate: true,
                    deviceSubgraphs: [],
                    ...options,
                }),
            );
        });
    };

    // Repeats open unrolled, so a test about folded rendering folds first — through
    // the toolbar, so component state and the delivered graph agree. #1977
    const renderFolded = (operations = REPEAT_OPERATION_LIST) => {
        const view = renderGraph(operations);
        fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
        deliver(operations, { expandedBlockIds: [] });
        return view;
    };

    it('hands the worker every field detection fingerprints on', () => {
        // The fixture used to reimplement this mapping and drop three of its
        // fields, `inputShapes` among them — so every folding assertion in this
        // file ran against a source shape production never emits, and deleting
        // `inputShapes` from the real mapping would have over-folded live graphs
        // with the suite green.
        renderGraph(REPEAT_OPERATION_LIST);

        const mapped = harness.sourceOperations;
        expect(mapped).not.toBeNull();
        expect(mapped).toHaveLength(REPEAT_OPERATION_LIST.length);
        for (const mappedOperation of mapped ?? []) {
            expect(mappedOperation.inputShapes).toBeDefined();
            expect(mappedOperation).toHaveProperty('durationSeconds');
            expect(mappedOperation).toHaveProperty('memoryDeltaBytes');
            expect(mappedOperation).toHaveProperty('fusedActivation');
        }
    });

    it('parses a fused activation out of the arguments on the way to the worker', () => {
        // The detector reads op names, so an activation ttnn fuses into the matmul is
        // invisible to it unless this mapping lifts it out. Asserted end to end because
        // the parser passing its own unit tests says nothing about it being wired. #1976
        const withFusedGelu = REPEAT_OPERATION_LIST.map((candidate) =>
            candidate.id === 2
                ? {
                      ...candidate,
                      arguments: [
                          {
                              name: 'program_config',
                              value: 'Cfg(fused_activation=UnaryWithParam(op_type=UnaryOpType::GELU, params=[1]))',
                              parsedValue: null,
                          },
                      ],
                  }
                : candidate,
        );
        renderGraph(withFusedGelu);

        const mapped = harness.sourceOperations ?? [];

        expect(mapped.find((candidate) => candidate.id === 2)?.fusedActivation).toBe('gelu');
        // Only the op that declared one, and the raw argument string is not forwarded.
        expect(mapped.find((candidate) => candidate.id === 1)?.fusedActivation).toBeUndefined();
        expect(JSON.stringify(mapped)).not.toContain('UnaryWithParam');
    });

    it('selects nothing when the graph is entered without a named operation', () => {
        // The fallback that covers an op dropping out between builds also fired when
        // nothing was selected at all, so entry always selected the first node. #2007
        renderGraph();

        expect(lastFlowRender().nodes.some((node) => node.selected === true)).toBe(false);
        expect(document.querySelector('.op-graph-panel')).toBeNull();
    });

    it('frames the viewport once on entry, choosing a zoom', () => {
        renderGraph();

        // Keyed on the zoom, not the call count: a pan writes the viewport's existing
        // zoom back, so only the entry frame writes one it computed.
        expect(framedZooms()).toEqual([ENTRY_FITTED_ZOOM]);
    });

    it('frames without consulting getNode, which trails setNodes', () => {
        // The framing read `getNode` first and silently did nothing on entry, where the
        // store is still empty — green against a harness that answers, broken in the
        // app. Framing has to read the array it was handed. #2007
        flowStoreLag.isBlind = true;
        renderGraph();

        expect(framedZooms()).toEqual([ENTRY_FITTED_ZOOM]);
    });

    // The five-op fixture fits the pane, so the fit clamps at 1:1 rather than the floor.
    const ENTRY_FITTED_ZOOM = 1;
    // Only the entry frame computes a zoom; every pan writes `PANNED_ZOOM` back.
    const framedZooms = () =>
        (setViewport.mock.calls as unknown as [{ zoom: number }][])
            .map(([viewport]) => viewport.zoom)
            .filter((zoom) => zoom !== PANNED_ZOOM);

    it('frames on the operation the URL names, not the first node', () => {
        renderGraph(OPERATION_LIST, undefined, 3);

        // One move, and it is the frame: the pan that used to follow it read the
        // pre-tween viewport and put the zoom back to whatever it had been. #2007
        expect(framedZooms()).toEqual([ENTRY_FITTED_ZOOM]);
        expect(setViewport).toHaveBeenCalledTimes(1);
    });

    it('holds the viewport across a rebuild when the URL names an operation', () => {
        // `focusOperation`'s identity changes every build, so the URL effect re-ran and
        // panned back on every rebuild — against the pre-rebuild layout. #2007
        renderGraph(OPERATION_LIST, undefined, 3);
        setViewport.mockClear();

        act(() => {
            harness.onBuilt?.(
                buildOpGraph(harness.sourceOperations ?? sourceFor(OPERATION_LIST), {
                    hideDeallocate: false,
                    deviceSubgraphs: [],
                }),
            );
        });

        expect(setViewport).not.toHaveBeenCalled();
    });

    it('pans to the URL operation again after the segment is cleared and renamed', () => {
        // The latch held the old id when the segment went away, so returning to the same
        // op in one mount looked already handled and never moved. #2008
        const { rerender } = renderGraph(OPERATION_LIST, undefined, 3);
        const atNamed = (id?: number) => graphElement(OPERATION_LIST, undefined, id);

        rerender(atNamed(undefined));
        setViewport.mockClear();
        rerender(atNamed(3));

        expect(setViewport).toHaveBeenCalled();
    });

    it('preserves the zoom on every move that is not entry', () => {
        // The other half of the policy: a later move may reposition, never rescale.
        const { rerender } = renderGraph(OPERATION_LIST, undefined, 1);
        setViewport.mockClear();

        rerender(graphElement(OPERATION_LIST, undefined, 5));

        expect(setViewport).toHaveBeenCalled();
        for (const [viewport] of setViewport.mock.calls as unknown as [{ zoom: number }][]) {
            expect(viewport.zoom).toBe(PANNED_ZOOM);
        }
    });

    it('recenters an already-visible node when the user asks', () => {
        // The reveal movers are minimal, which is the right policy for the view
        // moving on its own: they nudge a target to the nearest usable edge and do
        // nothing once it fits. Recenter went through that path, so the button
        // either did nothing or shoved the node into a corner. What it promises is
        // the middle. The already-fits half of that is pinned directly on
        // `centerPanShift` in opGraphEntryViewport.spec. #2007
        renderGraph();
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);

        const recenter = screen.getByLabelText('Recenter on operation 3');
        setViewport.mockClear();
        fireEvent.click(recenter);

        expect(setViewport).toHaveBeenCalledTimes(1);
        const viewport = firstPan();
        // Pans only. Recenter is an explicit request to move, not a licence to
        // rescale: the zoom stays wherever the user left it.
        expect(viewport.zoom).toBe(PANNED_ZOOM);
        // The node's centre lands in the middle of the space the toolbar and the side
        // column leave, rather than the middle of the raw pane.
        const centreX = (STORE_NODE.width / 2) * PANNED_ZOOM;
        const centreY = (STORE_NODE.height / 2) * PANNED_ZOOM;
        expect(viewport.x + centreX).toBeCloseTo((PANE.width - SIDE_WIDTH) / 2, 5);
        expect(viewport.y + centreY).toBeCloseTo(TOOLBAR_HEIGHT + (PANE.height - TOOLBAR_HEIGHT) / 2, 5);
    });

    it("centres an already-visible node from the toolbar's Center button, as Recenter does", () => {
        // Clear of the toolbar and the details, so the minimal reveal leaves it where it is. #2471
        absolutePositionById.set('3', { x: 400, y: 800 });
        renderGraph();
        setViewport.mockClear();
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);
        expect(setViewport).not.toHaveBeenCalled();

        fireEvent.click(screen.getByLabelText('Recenter on operation 3'));
        const recentred = firstPan();
        setViewport.mockClear();
        runBuild.mockClear();

        fireEvent.click(screen.getByLabelText('Center on operation 3'));

        // Recenter's spec above pins the centring maths; this one pins that Center takes the same path.
        expect(setViewport).toHaveBeenCalledTimes(1);
        expect(firstPan()).toEqual(recentred);
        expect(runBuild).not.toHaveBeenCalled();
    });

    it('holds the viewport across a rebuild', () => {
        // Every rebuild re-armed the focus, so toggling a filter yanked the viewport
        // back and reset the zoom, discarding wherever the user had panned. #2007
        renderGraph();
        setViewport.mockClear();

        act(() => {
            harness.onBuilt?.(
                buildOpGraph(harness.sourceOperations ?? sourceFor(OPERATION_LIST), {
                    hideDeallocate: false,
                    deviceSubgraphs: [],
                }),
            );
        });

        expect(setViewport).not.toHaveBeenCalled();
    });

    it('clears a selection the rebuild dropped rather than choosing another', () => {
        renderGraph();
        emitNodeChanges([{ type: 'select', id: '3', selected: true }]);
        expect(lastFlowRender().nodes.find((node) => node.id === '3')?.selected).toBe(true);

        // An op can go on a rebuild — isolated, or filtered as a deallocate.
        harness.sourceOperations = sourceFor(OPERATION_LIST.filter((op) => op.id !== 3));
        act(() => {
            harness.onBuilt?.(
                buildOpGraph(harness.sourceOperations ?? [], { hideDeallocate: true, deviceSubgraphs: [] }),
            );
        });

        expect(lastFlowRender().nodes.some((node) => node.selected === true)).toBe(false);
        // Read through the panel too: with the node itself gone, the flow array alone
        // cannot tell a cleared selection from a selection pointing at nothing.
        expect(document.querySelector('.op-graph-panel')).toBeNull();
    });

    it('frames again when the report changes, having survived the remount it never gets', () => {
        // The latch is a ref and this component is not remounted on a report change, so
        // the second report opened wherever the first was left. #2007
        renderGraph();
        setViewport.mockClear();

        act(() => {
            getDefaultStore().set(activeProfilerReportAtom, { path: '/reports/second' } as ReportFolder);
        });
        act(() => {
            harness.onBuilt?.(
                buildOpGraph(harness.sourceOperations ?? sourceFor(OPERATION_LIST), {
                    hideDeallocate: true,
                    deviceSubgraphs: [],
                }),
            );
        });

        expect(setViewport).toHaveBeenCalledTimes(1);
    });

    it('frames the new report without the empty-pane guard writing the old zoom back', () => {
        // The guard and the entry frame run on the same commit, the guard second.
        // The frame clears `pendingEntryFrameRef` before returning, so the guard's
        // check on it passes — and `getViewport` is still pre-tween, so the guard
        // saw the old viewport, decided the new graph was off screen, and panned
        // from it, putting the old zoom back over the one the frame chose. Only
        // visible with the reader panned away, which is why the fixed origin hid
        // it. #2008
        renderGraph();
        viewportState.current = { x: -11861, y: -3000, zoom: PANNED_ZOOM };
        setViewport.mockClear();

        act(() => {
            getDefaultStore().set(activeProfilerReportAtom, { path: '/reports/second' } as ReportFolder);
        });
        act(() => {
            harness.onBuilt?.(
                buildOpGraph(harness.sourceOperations ?? sourceFor(OPERATION_LIST), {
                    hideDeallocate: true,
                    deviceSubgraphs: [],
                }),
            );
        });

        const zooms = (setViewport.mock.calls as unknown as [{ zoom: number }][]).map(([viewport]) => viewport.zoom);
        // One write, and not the stale zoom: the frame picks the entry scale and
        // nothing may follow it with the pre-tween one.
        expect(zooms).toHaveLength(1);
        expect(zooms[0]).not.toBe(PANNED_ZOOM);
    });

    it('ignores a nodes commit that is not a rebuild, mid-tween', () => {
        // The other half of the window. React Flow measures the new nodes and
        // pushes `dimensions` changes for them, so the array is replaced again a
        // frame or two after mount — still inside `FOCUS_DURATION_MS`, where
        // `getViewport` is short of where the frame is taking it. A one-shot flag
        // consumed on the frame's own commit is already spent by then, so the guard
        // ran and wrote the mid-tween zoom back.
        //
        // Driving `setNodes` stands in for that: `applyNodeChanges` is a bare mock,
        // so `emitNodeChanges` never replaces the array, and array identity is the
        // only thing this effect keys on. #2008
        renderGraph();
        viewportState.current = { x: -11861, y: -3000, zoom: PANNED_ZOOM };
        setViewport.mockClear();

        act(() => {
            getDefaultStore().set(activeProfilerReportAtom, { path: '/reports/second' } as ReportFolder);
        });
        act(() => {
            harness.onBuilt?.(
                buildOpGraph(harness.sourceOperations ?? sourceFor(OPERATION_LIST), {
                    hideDeallocate: true,
                    deviceSubgraphs: [],
                }),
            );
        });
        act(() => {
            harness.setNodes?.((previous) => [...previous]);
        });

        const zooms = (setViewport.mock.calls as unknown as [{ zoom: number }][]).map(([viewport]) => viewport.zoom);
        // Still exactly the frame's write. A measurement commit is not a rebuild and
        // must not reach the guard at all.
        expect(zooms).toHaveLength(1);
        expect(zooms[0]).not.toBe(PANNED_ZOOM);
    });

    it('pans to a narrowed graph the reader can no longer see', () => {
        // The other side of the guard above: it must still fire when the rebuild
        // really does leave an empty pane. A range change lays the new graph out
        // near the origin while the reader is panned far away, and pinning the
        // harness viewport at the origin meant no test could tell the guard
        // working from the guard never running. #2008
        renderGraph();
        viewportState.current = { x: -11861, y: -3000, zoom: PANNED_ZOOM };
        setViewport.mockClear();

        const narrowed = OPERATION_LIST.slice(0, 3);
        harness.sourceOperations = sourceFor(narrowed);
        act(() => {
            harness.onBuilt?.(buildOpGraph(sourceFor(narrowed), { hideDeallocate: true, deviceSubgraphs: [] }));
        });

        expect(setViewport).toHaveBeenCalledTimes(1);
        const viewport = firstPan();
        // Pans, never rescales: this is not entry.
        expect(viewport.zoom).toBe(PANNED_ZOOM);
    });

    it('leaves a graph the reader can still see where it is', () => {
        // The guard's whole premise. Same rebuild, viewport left at the origin
        // where the new graph is plainly visible, so nothing may move.
        renderGraph();
        setViewport.mockClear();

        const narrowed = OPERATION_LIST.slice(0, 3);
        harness.sourceOperations = sourceFor(narrowed);
        act(() => {
            harness.onBuilt?.(buildOpGraph(sourceFor(narrowed), { hideDeallocate: true, deviceSubgraphs: [] }));
        });

        expect(setViewport).not.toHaveBeenCalled();
    });

    it('holds the viewport on an unroll instead of recentring on the selection', () => {
        // The anchor and the selection tween fight for the viewport; the anchor
        // has to win, or the graph jumps to whatever the selection fell back to.
        // Both stubs were inert, so neither half of this was observable. #1944
        renderFolded();
        setCenter.mockClear();
        setViewport.mockClear();

        fireEvent.click(screen.getAllByRole('button', { name: 'Expand 2 operations' })[0]);
        deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: [FIRST_BLOCK_ID] });

        expect(setViewport).toHaveBeenCalledTimes(1);
        expect(setCenter).not.toHaveBeenCalled();
    });

    describe('keyboard focus', () => {
        const FAN_OPERATIONS: GraphFixtureOperation[] = [
            operation(1, 'ttnn.to_device', [3]),
            operation(2, 'ttnn.to_device', [3]),
            operation(3, 'ttnn.linear', [4]),
            operation(4, 'ttnn.layer_norm', []),
        ];
        const FAN_ID = 'weights:1-2';

        it('moves to the chip on the container as a weight fan opens, and back as it folds', () => {
            renderGraph(FAN_OPERATIONS);
            deliver(FAN_OPERATIONS, { collapseWeightLoads: true });

            pressEnterOn(screen.getByRole('button', { name: 'Expand 2 operations' }));
            deliver(FAN_OPERATIONS, { collapseWeightLoads: true, expandedBlockIds: [FAN_ID] });
            nextFrame();
            expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Collapse 2 operations' }));

            pressEnterOn(screen.getByRole('button', { name: 'Collapse 2 operations' }));
            deliver(FAN_OPERATIONS, { collapseWeightLoads: true, expandedBlockIds: [] });
            nextFrame();
            expect(document.activeElement).toBe(screen.getByRole('button', { name: 'Expand 2 operations' }));
        });

        it('moves to the first member when a repeat opens, since an open repeat has no chip', () => {
            renderFolded();

            pressEnterOn(screen.getAllByRole('button', { name: 'Expand 2 operations' })[0]);
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: [FIRST_BLOCK_ID] });
            nextFrame();

            expect(document.activeElement).toBe(renderedNode('2'));
        });

        it('moves to the fan holding the first member when that fan forms as the repeat opens', () => {
            const FIRST_MEMBER_IN_FAN: GraphFixtureOperation[] = [
                operation(1, 'ttnn.to_device', [11]),
                operation(2, 'ttnn.to_device', [11]),
                operation(3, 'ttnn.to_device', [12]),
                operation(4, 'ttnn.to_device', [12]),
                operation(11, 'ttnn.linear', [12]),
                operation(12, 'ttnn.relu', [21]),
                operation(21, 'ttnn.linear', [22]),
                operation(22, 'ttnn.relu', [30]),
                operation(30, 'ttnn.softmax', []),
            ];
            renderGraph(FIRST_MEMBER_IN_FAN);
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(FIRST_MEMBER_IN_FAN, { collapseWeightLoads: true, expandedBlockIds: [] });

            pressEnterOn(within(renderedNode('block:1')!).getByRole('button', { name: 'Expand 2 operations' }));
            deliver(FIRST_MEMBER_IN_FAN, { collapseWeightLoads: true, expandedBlockIds: lastAskedExpandedIds() });
            nextFrame();

            expect(renderedNode('block:1')).toBeNull();
            expect(document.activeElement).toBe(renderedNode('weights:1-2'));
        });

        it('stays where a pointer click left it', () => {
            renderFolded();

            clickWithPointer(screen.getAllByRole('button', { name: 'Expand 2 operations' })[0]);
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: [FIRST_BLOCK_ID] });
            nextFrame();

            expect(document.activeElement).toBe(document.body);
        });
    });

    it('does not refold a weight fan when Expand all is clicked', () => {
        // Expand all owns grouping blocks, not fans, but both live in one expansion set.
        // Replacing that set dropped every fan the user had opened — and because
        // `areAllBlocksExpanded` only inspects the grouping blocks it then read true and
        // disabled the button, leaving no route back to a fully unrolled graph. #1980
        const withFanAndRepeats: GraphFixtureOperation[] = [
            ...REPEAT_OPERATION_LIST,
            operation(7, 'ttnn.to_device', [6]),
            operation(8, 'ttnn.to_device', [6]),
        ];
        renderGraph(withFanAndRepeats);
        // Collapse first: with the blocks unrolled, opening a fan marks every grouping block
        // expanded too, which disables Expand all and puts the bug out of reach.
        fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
        deliver(withFanAndRepeats, { collapseWeightLoads: true, expandedBlockIds: [] });

        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, 'weights:7-8'));
        });
        runBuild.mockClear();
        fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));

        expect((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds).toEqual(
            expect.arrayContaining(['weights:7-8']),
        );
    });

    it('does not refold a weight fan when Collapse all is clicked', () => {
        // The mirror of the case above, and it was still broken after that one was
        // fixed: Collapse all replaced the whole set, so a fan the user had opened folded
        // itself along with the grouping blocks the button actually owns. Collapse means
        // "collapse what this detector found". #1980
        const withFanAndRepeats: GraphFixtureOperation[] = [
            ...REPEAT_OPERATION_LIST,
            operation(7, 'ttnn.to_device', [6]),
            operation(8, 'ttnn.to_device', [6]),
        ];
        renderGraph(withFanAndRepeats);
        // The repeats open unrolled, so this is the path a user actually takes: open a
        // fan, then fold the repeats away to read the model's shape.
        deliver(withFanAndRepeats, { collapseWeightLoads: true });
        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, 'weights:7-8'));
        });
        const opened = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
        expect(opened).toEqual(expect.arrayContaining(['weights:7-8']));
        deliver(withFanAndRepeats, { collapseWeightLoads: true, expandedBlockIds: opened });

        runBuild.mockClear();
        fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));

        expect((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds).toEqual(['weights:7-8']);
    });

    it('folds an unrolled fan from a member, dropping the ids that would re-open it', () => {
        // This test used to pin the opposite — that no route existed — with a note
        // saying it would fail once fans became first-class and the cleanup had to
        // arrive with it. It did, so both halves are asserted here now.
        //
        // The builder reads any remembered id whose membership covers these operations
        // as "the reader opened this", so deleting the fan's own id is not enough: a
        // decision recorded under a pre-merge name survives and re-opens the fan on
        // the next build. #1988, #2028
        const withFan: GraphFixtureOperation[] = [
            operation(1, 'ttnn.to_device', [3]),
            operation(2, 'ttnn.to_device', [3]),
            operation(3, 'ttnn.linear', [4]),
            operation(4, 'ttnn.layer_norm', []),
        ];
        renderGraph(withFan);
        deliver(withFan, { collapseWeightLoads: true });

        // Open it, then deliver the graph that produces — members as plain nodes.
        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, 'weights:1-2'));
        });
        deliver(withFan, { collapseWeightLoads: true, expandedBlockIds: ['weights:1-2'] });
        const member = nodeById(lastFlowRender().nodes, '1');
        expect(member.data.blockInstanceId).toBeUndefined();

        runBuild.mockClear();
        act(() => {
            harness.onNodeDoubleClick?.(null, member);
        });

        // The member is a route back, and the fold leaves nothing behind that covers it.
        expect(runBuild).toHaveBeenCalled();
        expect((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds).toEqual([]);
    });

    // The container is drawn but stands for nothing, and three consumers have to be
    // told so separately. Each of these pins one of them: #2028 regressed prev/next
    // once already, on a green suite, because dropping `memberOperationIds` was
    // mistaken for the whole answer.
    describe('an unrolled fan container is chrome, and every reader has to agree (#2028)', () => {
        // Member 1 decomposes, which is what lets the device-op test below open a
        // subgraph inside the container.
        const FAN_CHAIN: GraphFixtureOperation[] = [
            withDeviceOperations(operation(1, 'ttnn.to_device', [3]), ['AlphaDeviceOperation', 'BetaDeviceOperation']),
            operation(2, 'ttnn.to_device', [3]),
            operation(3, 'ttnn.linear', [4]),
            operation(4, 'ttnn.layer_norm', []),
        ];

        const unrolledFan = () => {
            renderGraph(FAN_CHAIN);
            deliver(FAN_CHAIN, { collapseWeightLoads: true });
            act(() => {
                harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, 'weights:1-2'));
            });
            deliver(FAN_CHAIN, { collapseWeightLoads: true, expandedBlockIds: ['weights:1-2'] });
        };

        it('says nothing when the container itself is clicked', () => {
            // React Flow reports a click on a node it will not select, so `selectable:
            // false` alone leaves the handler to describe the container -- and the
            // container's `operationId` is its first member's, so it described that
            // member. The reader clicked the box, not the node inside it.
            unrolledFan();

            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, 'weights:1-2'));
            });

            expect(screen.queryByLabelText(/Recenter on operation 1$/)).toBeNull();
            expect(screen.queryByRole('heading', { name: /1 ttnn.to_device/ })).toBeNull();
        });

        it('leaves the operation sequence to the members, so next from one is the next one', () => {
            // Indexed, the container took operation 1's cursor -- `buildPositionByOperationId`
            // is first-wins and the container is emitted ahead of its members -- so
            // stepping forward from member 1 named member 1.
            unrolledFan();
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '1'));
            });

            expect(screen.getByRole('button', { name: 'Go to next operation 2' })).toBeTruthy();
        });

        it('opens a folded fan for a slowest-operations row naming an operation inside it (#2086)', () => {
            renderGraph(FAN_CHAIN, perfRowsFor(FAN_CHAIN));
            deliver(FAN_CHAIN, { collapseWeightLoads: true });
            fireEvent.click(hotOpsSwitch());
            // Behind the column, so the member lands there unless the reveal moves it.
            absolutePositionById.set('weights:1-2', { x: 1500, y: 600 });
            runBuild.mockClear();

            fireEvent.click(slowestRow('2 ttnn.to_device'));

            const asked = lastAskedExpandedIds();
            expect(asked).toEqual(expect.arrayContaining(['weights:1-2']));
            setViewport.mockClear();
            deliver(FAN_CHAIN, { collapseWeightLoads: true, expandedBlockIds: asked });

            const { nodes } = lastFlowRender();
            const member = nodeById(nodes, '2');
            expect(member.selected).toBe(true);
            expect(hasClass(member, REVEALED_NODE_CLASS)).toBe(true);
            expect(screen.getByRole('heading', { name: '2 ttnn.to_device' })).toBeInTheDocument();
            // A member is positioned inside its container, so the pan has to resolve it to the pane. #2028
            expect(member.parentId).toBe('weights:1-2');
            const [viewport] = setViewport.mock.calls.at(-1) as unknown as [{ x: number; zoom: number }];
            expect(paneRightEdge('2', viewport)).toBeCloseTo(PANE.width - SIDE_WIDTH - REVEAL_MARGIN_PX);
        });

        it('opens a folded fan for a URL naming an operation inside it', () => {
            // A folded fan buries an operation exactly as a folded grouping block
            // does, but the unroll asked only `detectedBlocks` -- and was gated on
            // that list being non-empty, so with fans alone it never ran. The link
            // landed on the fan.
            renderGraph(FAN_CHAIN, undefined, 2);
            runBuild.mockClear();
            deliver(FAN_CHAIN, { collapseWeightLoads: true });

            expect(lastAskedExpandedIds()).toEqual(expect.arrayContaining(['weights:1-2']));
        });

        it.todo('opens the fan a weight load joins once its folded block unrolls, for a URL naming it (#2145)');

        it('stays lit when a member matches the filter, and dims when none does', () => {
            // The container can never match on its own -- it is chrome, so it is not in
            // the index the matches come from -- and React Flow renders children as
            // siblings, so the parent's opacity does not cascade. Without this the
            // reader got a ghost box at 18% around two fully lit nodes.
            unrolledFan();

            typeFilter('to_device');
            const lit = lastFlowRender().nodes;
            expect(hasClass(nodeById(lit, 'weights:1-2'), 'op-graph-node-match')).toBe(true);
            expect(hasClass(nodeById(lit, '1'), 'op-graph-node-match')).toBe(true);

            // And it discriminates: a filter no member matches leaves the box dimmed
            // with everything else.
            typeFilter('layer_norm');
            const dim = lastFlowRender().nodes;
            expect(hasClass(nodeById(dim, 'weights:1-2'), 'op-graph-node-match')).toBe(false);
            expect(hasClass(nodeById(dim, '4'), 'op-graph-node-match')).toBe(true);
        });

        it('drops a member device-op expansion when the fan folds over it', () => {
            // `withoutBlockMembers` runs only for an instance the handler can resolve,
            // and a fan is never in `detectedBlocks` -- so the subgraph stayed in
            // `expandedOperationIds`, drawn nowhere and rebuilt into every later
            // build's payload with no route back to close it.
            unrolledFan();
            act(() => {
                harness.onBuilt?.(
                    buildOpGraph(harness.sourceOperations ?? sourceFor(FAN_CHAIN), {
                        hideDeallocate: true,
                        deviceSubgraphs: [],
                        collapseWeightLoads: true,
                        expandedBlockIds: ['weights:1-2'],
                    }),
                );
            });
            fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));
            expect(
                ((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).deviceSubgraphs ?? []).map(
                    (subgraph) => subgraph.operationId,
                ),
            ).toEqual([1]);

            runBuild.mockClear();
            act(() => {
                harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, '1'));
            });

            expect((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).deviceSubgraphs).toEqual([]);
        });

        it('says nothing about an operation when the perf tooltip meets the container', () => {
            // The click path treats the box as chrome; the hover path read
            // `node.data.operationId` off every node it was given, and the container's
            // is its first member's -- so the box reported that member's duration and
            // rank as though it were an operation.
            renderGraph(FAN_CHAIN, perfRowsFor(FAN_CHAIN));
            deliver(FAN_CHAIN, { collapseWeightLoads: true });
            act(() => {
                harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, 'weights:1-2'));
            });
            deliver(FAN_CHAIN, { collapseWeightLoads: true, expandedBlockIds: ['weights:1-2'] });
            enableOverlay();

            // A member answers, so the chip is reachable in this fixture at all.
            hoverNode('1');
            expect(document.querySelector('.op-graph-perf-hover')).not.toBeNull();

            hoverNode('weights:1-2');

            expect(document.querySelector('.op-graph-perf-hover')).toBeNull();
        });

        it('forgets its fans when the report changes', () => {
            // Operation ids restart per report, so fans from the last one name
            // operations in this one that have nothing to do with them. `detectedBlocks`
            // was already cleared here; `weightFans` became load-bearing when the URL
            // reveal learned to ask it, since that latch fires once and would spend
            // itself on a fan the new report does not have.
            unrolledFan();
            expect(lastFlowRender().nodes.some((node) => node.id === 'weights:1-2')).toBe(true);

            act(() => {
                getDefaultStore().set(activeProfilerReportAtom, {
                    path: '/reports/other',
                    reportName: 'other',
                } as ReportFolder);
            });

            // The panel is the visible reader of `weightFans`: with a stale list it
            // still describes a fan of the previous report's operations.
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '1'));
            });
            expect(screen.queryByRole('heading', { name: '2 weight loads' })).toBeNull();
        });

        // Both cases below need a fan and a grouping block in the same graph: with a
        // fan-only fixture the two things they pin are indistinguishable from the
        // behaviour they replaced.
        // Identical source names, so the detector groups each pair as a repeat *and*
        // each pair is still a fan while that block is unrolled -- which is the only
        // way an operation has two owners at once. A folded block claims its members
        // before any fan can form, so the overlap needs the block open.
        const FAN_AND_REPEATS: GraphFixtureOperation[] = [
            operation(1, 'ttnn.to_device', [11]),
            operation(2, 'ttnn.to_device', [11]),
            operation(3, 'ttnn.to_device', [12]),
            operation(4, 'ttnn.to_device', [12]),
            operation(11, 'ttnn.linear', [12]),
            operation(12, 'ttnn.relu', [21]),
            operation(21, 'ttnn.linear', [22]),
            operation(22, 'ttnn.relu', [30]),
            operation(30, 'ttnn.softmax', []),
        ];

        it('opens a folded fan from a URL without folding every grouping block with it', () => {
            // `null` is "nothing has been folded", which renders every block unrolled,
            // so writing a set naming only the fan folds all of them. On a fan-only
            // graph `previous ?? []` and the materialisation agree, which is why the
            // other URL test cannot fail for this.
            // Mounted straight onto the graph the view actually asks for -- fans on.
            // `renderGraph`'s own mount build leaves `collapseWeightLoads` off, and
            // with grouping blocks present that is enough to open the gate and spend
            // the once-only latch before any fan exists.
            render(graphElement(FAN_AND_REPEATS, undefined, 1));
            runBuild.mockClear();
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true });

            const asked = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds ?? [];

            expect(asked).toEqual(expect.arrayContaining(['weights:1-2']));
            // The grouping blocks carried in beside it. `previous ?? []` asks for the
            // fan alone, and a set naming one instance folds every block not in it.
            expect(asked.filter((id) => !id.startsWith('weights:')).length).toBeGreaterThan(0);
        });

        it('opens the block, not just the fan, for a URL naming an op right after the block folds', () => {
            // Until the rebuild lands, op 1 still reads as folded into its fan and its block. #2086
            const { rerender } = renderGraph(FAN_AND_REPEATS);
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true });
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));

            rerender(
                withDetails(
                    FAN_AND_REPEATS,
                    <MemoryRouter>
                        <OperationGraphReactFlow
                            operationList={FAN_AND_REPEATS}
                            summaryById={summaryByIdFor(FAN_AND_REPEATS)}
                            isPerfReportLoaded={false}
                            operationId={1}
                        />
                    </MemoryRouter>,
                ),
            );

            expect(lastAskedExpandedIds()).toContain('block:1');
        });

        it("opens the fan a row's op joins once its folded block unrolls (#2086)", () => {
            // No fan exists to open at the click: the folded block keeps op 1 out of fan
            // detection, and unrolling it alone landed the row on a newly folded fan.
            renderGraph(FAN_AND_REPEATS, perfRowsFor(FAN_AND_REPEATS));
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: [] });
            expect(lastFlowRender().nodes.some((node) => node.id.startsWith('weights:'))).toBe(false);
            fireEvent.click(hotOpsSwitch());
            runBuild.mockClear();

            fireEvent.click(slowestRow('1 ttnn.to_device'));

            expect(runBuild).toHaveBeenCalledTimes(1);
            const asked = lastAskedExpandedIds();
            // The decision is about op 1's fan alone; the other block's fan stays the reader's to open.
            expect(asked?.some((id) => weightFanIdCovers(id, [3, 4]))).toBe(false);
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: asked });

            const member = nodeById(lastFlowRender().nodes, '1');
            expect(member.parentId).toBe('weights:1-2');
            expect(member.selected).toBe(true);
            expect(hasClass(member, REVEALED_NODE_CLASS)).toBe(true);
            expect(screen.getByRole('heading', { name: '1 ttnn.to_device' })).toBeInTheDocument();
            expect(screen.queryByLabelText('Selected block details')).toBeNull();
        });

        // Op 1's row with repeats folded: it opens `block:1` and the fan op 1 joins there.
        const openRowIntoFoldedBlock = () => {
            renderGraph(FAN_AND_REPEATS, perfRowsFor(FAN_AND_REPEATS));
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: [] });
            fireEvent.click(hotOpsSwitch());
            fireEvent.click(slowestRow('1 ttnn.to_device'));
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: lastAskedExpandedIds() });
        };

        it('opens the block, not just the fan, for a row clicked right after the block folds', () => {
            // Until the rebuild lands, op 1 still reads as folded into its fan and its block, and
            // opening the fan alone left the block folded around it.
            renderGraph(FAN_AND_REPEATS, perfRowsFor(FAN_AND_REPEATS));
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true });
            fireEvent.click(hotOpsSwitch());
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));

            fireEvent.click(slowestRow('1 ttnn.to_device'));

            const asked = lastAskedExpandedIds() ?? [];
            expect(asked).toContain('block:1');
            // The block alone would land the row on the fan op 1 joins there, still folded: #2086 as reported.
            expect(asked.some((id) => weightFanIdCovers(id, [1]))).toBe(true);
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: asked });

            const member = nodeById(lastFlowRender().nodes, '1');
            expect(member.parentId).toBe('weights:1-2');
            expect(member.selected).toBe(true);
            expect(hasClass(member, REVEALED_NODE_CLASS)).toBe(true);
        });

        it('keeps every grouping block unrolled when a row opens a fan before anything was folded', () => {
            // `null` renders every block unrolled, so a set naming only the fan would fold all of them. #1977
            renderGraph(FAN_AND_REPEATS, perfRowsFor(FAN_AND_REPEATS));
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true });
            fireEvent.click(hotOpsSwitch());
            runBuild.mockClear();

            fireEvent.click(slowestRow('1 ttnn.to_device'));

            expect(lastAskedExpandedIds()).toEqual(
                expect.arrayContaining(['block:1', 'block:3', 'block:11', 'block:21', 'weights:1-2']),
            );
        });

        it('lets the reader fold the fan a row opened', () => {
            openRowIntoFoldedBlock();
            expect(nodeById(lastFlowRender().nodes, '1').parentId).toBe('weights:1-2');

            act(() => {
                harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, '1'));
            });
            const folded = lastAskedExpandedIds() ?? [];
            expect(folded.some((id) => weightFanIdCovers(id, [1, 2]))).toBe(false);
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: folded });

            expect(lastFlowRender().nodes.some((node) => node.id === '1')).toBe(false);
            expect(nodeById(lastFlowRender().nodes, 'weights:1-2')).toBeDefined();
        });

        it("reopens a row's fan with its block, as a decision the reader made", () => {
            // Fan decisions outlive grouping folds, and the row's is one: the reader asked to see op 1.
            openRowIntoFoldedBlock();
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: lastAskedExpandedIds() });
            expect(lastFlowRender().nodes.some((node) => node.id === '1')).toBe(false);

            fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: lastAskedExpandedIds() });

            expect(nodeById(lastFlowRender().nodes, '1').parentId).toBe('weights:1-2');
        });

        it('records no fan decision for a row while weight loads are not collapsed', () => {
            // Remembered, it would open op 1's fan the next time the switch folds weight loads.
            renderGraph(FAN_AND_REPEATS, perfRowsFor(FAN_AND_REPEATS));
            fireEvent.click(screen.getByLabelText('Collapse weight loads'));
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(FAN_AND_REPEATS, { expandedBlockIds: [] });
            fireEvent.click(hotOpsSwitch());
            runBuild.mockClear();

            fireEvent.click(slowestRow('1 ttnn.to_device'));

            const asked = lastAskedExpandedIds() ?? [];
            expect(asked).toContain('block:1');
            expect(asked.filter((id) => id.startsWith('weights:'))).toEqual([]);
        });

        it('folds the fan a shared member sits in, not the block around it', () => {
            // Operation 1 is in `block:1` and in `weights:1-2`, and with the block
            // unrolled both own it. `ownersOf` is innermost-first so a double-click on
            // the member folds the nearer owner -- the container drawn around the node
            // the reader clicked -- and not the block it is also inside. Every other
            // fold-from-member test uses a fan-only graph, where the order cannot show.
            renderGraph(FAN_AND_REPEATS);
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true });
            act(() => {
                harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, 'weights:1-2'));
            });
            const opened = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds ?? [];
            deliver(FAN_AND_REPEATS, { collapseWeightLoads: true, expandedBlockIds: opened });
            const member = nodeById(lastFlowRender().nodes, '1');
            expect(member.parentId, 'the member is inside the container').toBe('weights:1-2');

            runBuild.mockClear();
            act(() => {
                harness.onNodeDoubleClick?.(null, member);
            });

            const after = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds ?? [];
            expect(after, 'the fan folded').not.toContain('weights:1-2');
            expect(after, 'the block around it did not').toContain('block:1');
        });

        it('folds one half of a split fan without taking the other half with it', () => {
            // A grouping fold merges two fans; the reader opens the merged one; the
            // grouping unrolls and it splits back into two, both held open by the one
            // remembered superset. Dropping that superset to fold one fan was the only
            // thing keeping the other open, so both closed -- the graph-wide reset in
            // miniature. #1988, #2028
            const chain: GraphFixtureOperation[] = [
                // Distinct source names, or the detector groups the two pairs as
                // repeats and folding claims them before any fan can form.
                operation(1, 'ttnn.to_device_a', [11]),
                operation(2, 'ttnn.to_device_b', [11]),
                operation(3, 'ttnn.to_device_c', [12]),
                operation(4, 'ttnn.to_device_d', [12]),
                operation(11, 'ttnn.linear', [12]),
                operation(12, 'ttnn.relu', [21]),
                operation(21, 'ttnn.linear', [22]),
                operation(22, 'ttnn.relu', [30]),
                operation(30, 'ttnn.softmax', []),
            ];
            renderGraph(chain);
            // Folded grouping merges the two consumers, so all four sources are one fan.
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(chain, { collapseWeightLoads: true, expandedBlockIds: [] });
            const merged = lastFlowRender().nodes.find((node) => node.id.startsWith('weights:'));
            expect(merged, 'a merged fan').toBeDefined();
            act(() => {
                harness.onNodeDoubleClick?.(null, merged as OpGraphFlowNode);
            });
            const openedMerged = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds ?? [];

            // Unrolling the grouping splits it in two, both open under that one id.
            fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));
            const openedSplit = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
            expect(openedSplit, 'the fan decision survives the grouping unroll').toEqual(
                expect.arrayContaining([...openedMerged]),
            );
            deliver(chain, { collapseWeightLoads: true, expandedBlockIds: openedSplit });
            const containers = lastFlowRender()
                .nodes.filter((node) => node.id.startsWith('weights:'))
                .map((node) => node.id);
            expect(containers).toHaveLength(2);

            runBuild.mockClear();
            act(() => {
                harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, containers[0]));
            });

            const after = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds ?? [];
            expect(after).not.toContain(containers[0]);
            expect(after).toContain(containers[1]);
        });

        it('folds from the container pill, the affordance this whole change is for', () => {
            // Every other fold test goes through `onNodeDoubleClick`. The pill takes a
            // different route -- `OpGraphBlockExpansionContext`, reached only when the
            // WEIGHT_GROUP type is registered and the container renders one -- so
            // unregistering the type or deleting the pill left the suite green.
            unrolledFan();

            fireEvent.click(screen.getByRole('button', { name: 'Collapse 2 operations' }));

            expect((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds).toEqual([]);
        });

        it('describes the fan, not its first member, when a folded one is selected', () => {
            // The reported symptom: the pill carried the selection ring while the panel
            // described one of the two operations inside it. `selectedBlock` reading
            // grouping blocks alone leaves the whole suite green without this.
            renderGraph(FAN_CHAIN);
            deliver(FAN_CHAIN, { collapseWeightLoads: true });

            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, 'weights:1-2'));
            });

            const panel = screen.getByLabelText('Selected block details');
            expect(panel).toHaveTextContent('2 weight loads');
            expect(panel).toHaveTextContent('ops 1, 2');
            expect(screen.queryByLabelText('Selected operation details')).toBeNull();
        });

        it('pans a fan member to where the store says it is, not to its offset from the container', () => {
            // A child's `position` is relative to its container, and reading it as a
            // flow coordinate sent the viewport to the top-left of the graph. Only the
            // store knows the resolved value, so the mock has to hold the two apart or
            // `pannableNodeAt` can go back to `getNode().position` unnoticed.
            unrolledFan();
            absolutePositionById.set('1', { x: 4000, y: 2000 });
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '1'));
            });

            setViewport.mockClear();
            fireEvent.click(screen.getByLabelText('Recenter on operation 1'));

            const viewport = firstPan();
            // Centred on the absolute position: read relatively the node looks like it
            // sits at the origin and the pan lands a whole graph away.
            expect(viewport.x + (4000 + STORE_NODE.width / 2) * PANNED_ZOOM).toBeCloseTo(
                (PANE.width - SIDE_WIDTH) / 2,
                5,
            );
        });

        it('orders the sequence by operation id, not by the order nodes are emitted', () => {
            // Members are emitted last, after their container, so in emission order
            // member 2 was the end of the graph and the consumer the start of it.
            unrolledFan();
            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '2'));
            });

            expect(screen.getByRole('button', { name: 'Go to next operation 3' })).toBeTruthy();
            expect(screen.getByRole('button', { name: 'Go to previous operation 1' })).toBeTruthy();
        });
    });

    it('folds a fan whose id a grouping merge changed under the reader', () => {
        // Fan identity is its membership, so folding the grouping blocks merges two
        // fans into one under a name the expansion set has never seen. Asking that set
        // by equality answered "not open", so the fold click computed unroll and the
        // fan could not be closed; and deleting only the on-screen id leaves the
        // pre-merge one behind for the builder to re-open from. #1988, #2028
        const chain: GraphFixtureOperation[] = [
            operation(1, 'ttnn.to_device', [11]),
            operation(2, 'ttnn.to_device', [12]),
            operation(3, 'ttnn.to_device', [12]),
            operation(11, 'ttnn.linear', [12]),
            operation(12, 'ttnn.relu', [21]),
            operation(21, 'ttnn.linear', [22]),
            operation(22, 'ttnn.relu', [30]),
            operation(30, 'ttnn.softmax', []),
        ];
        renderGraph(chain);
        // Repeats unrolled, so 11 and 12 draw apart and 2 and 3 are the only fan.
        deliver(chain, { collapseWeightLoads: true, grouping: OpGraphGrouping.REPEATS });
        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, 'weights:2-3'));
        });
        const opened = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
        expect(opened).toEqual(expect.arrayContaining(['weights:2-3']));

        // Folding the repeats merges 11 and 12, so op 1 joins the fan and it is
        // rebuilt as `weights:1-2-3` — an id nothing remembers.
        fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
        const folded = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
        deliver(chain, { collapseWeightLoads: true, grouping: OpGraphGrouping.REPEATS, expandedBlockIds: folded });
        expect(lastFlowRender().nodes.map((node) => node.id)).toEqual(expect.arrayContaining(['weights:1-2-3']));

        runBuild.mockClear();
        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, '2'));
        });

        // Folded, and the pre-merge id went with it — left behind, the next build
        // reads it as "the reader opened this" and the fan reopens forever.
        expect(runBuild).toHaveBeenCalled();
        const after = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
        expect(after).not.toContain('weights:2-3');
        expect(after).not.toContain('weights:1-2-3');
    });

    it('asks to unfold a weight fan when its expander is clicked', () => {
        // The reported bug had two halves and this is the one in the view: with grouping
        // unrolled by default the expansion set is `null`, which read as "everything is
        // expanded" — so the fan's expander tried to fold something already unrolled and
        // nothing happened. A fan is folded until named. #1980
        const withFan: GraphFixtureOperation[] = [
            operation(1, 'ttnn.to_device', [3]),
            operation(2, 'ttnn.to_device', [3]),
            operation(3, 'ttnn.linear', [4]),
            operation(4, 'ttnn.layer_norm', []),
        ];
        renderGraph(withFan);
        // The stubbed worker does not read the view's options, so the fan-collapsed
        // graph is delivered explicitly.
        deliver(withFan, { collapseWeightLoads: true });
        runBuild.mockClear();

        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, 'weights:1-2'));
        });

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({ expandedBlockIds: expect.arrayContaining(['weights:1-2']) }),
        );
    });

    it('keeps the block-kind class when a restyle adds its own', () => {
        // The restyle memo replaces `className` outright. Seeded empty, the colour
        // vanished the moment anything was selected or filtered — and only while
        // selected, which is the hardest kind of styling bug to spot. #1982
        renderFolded();

        const folded = nodeById(lastFlowRender().nodes, FIRST_BLOCK_ID);
        expect(folded.className).toContain('op-graph-block-repeat');

        act(() => {
            harness.onNodeClick?.(null, folded);
        });

        const selected = nodeById(lastFlowRender().nodes, FIRST_BLOCK_ID);
        expect(selected.className).toContain('op-graph-block-repeat');
        expect(selected.className).toContain('op-graph-node-selected');
    });

    it('renders repeats unrolled on first layout and offers Collapse', () => {
        renderGraph(REPEAT_OPERATION_LIST);

        expect(lastFlowRender().nodes.map((node) => node.id)).toEqual(['1', '2', '3', '4', '5', '6']);
        expect(screen.getByRole('button', { name: 'Expand all repeats' })).toBeDisabled();
        expect(screen.getByRole('button', { name: 'Collapse all repeats' })).toBeEnabled();
        expect(screen.queryAllByRole('button', { name: 'Expand 2 operations' })).toHaveLength(0);
    });

    it('still reports the detections it did not apply, so Collapse is offered', () => {
        renderGraph(REPEAT_OPERATION_LIST);

        // The toolbar row is driven by the detections, not by the folded nodes, so an
        // unrolled first layout must still carry them or folding becomes unreachable.
        expect(screen.getByRole('button', { name: 'Collapse all repeats' })).toBeInTheDocument();
        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(expect.objectContaining({ expandedBlockIds: undefined }));
    });

    it('folds every instance from the toolbar', () => {
        renderFolded();

        expect(lastFlowRender().nodes.map((node) => node.id)).toEqual(['1', FIRST_BLOCK_ID, SECOND_BLOCK_ID, '6']);
        expect(screen.getAllByRole('button', { name: 'Expand 2 operations' })).toHaveLength(2);
    });

    it('folds only the double-clicked instance, leaving its siblings unrolled', () => {
        // `new Set(null)` is empty, so a naive delete from the unrolled default would
        // fold every instance instead of the one clicked. #1977
        renderGraph(REPEAT_OPERATION_LIST);
        runBuild.mockClear();

        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({ expandedBlockIds: [SECOND_BLOCK_ID] }),
        );
    });

    it('does not show the Repeats row when nothing was detected', () => {
        renderGraph();

        expect(screen.queryByRole('button', { name: 'Expand all repeats' })).toBeNull();
    });

    it('unrolls every instance from the toolbar and folds them back', () => {
        renderFolded();
        runBuild.mockClear();

        fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));
        const unrolled = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        expect(unrolled.expandedBlockIds).toEqual(expect.arrayContaining([FIRST_BLOCK_ID, SECOND_BLOCK_ID]));
        expect(unrolled.expandedBlockIds).toHaveLength(2);

        deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: unrolled.expandedBlockIds });
        expect(lastFlowRender().nodes.map((node) => node.id)).toEqual(['1', '2', '3', '4', '5', '6']);
        expect(screen.getByRole('button', { name: 'Expand all repeats' })).toBeDisabled();
        expect(screen.getByRole('button', { name: 'Collapse all repeats' })).toBeEnabled();

        runBuild.mockClear();
        fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(expect.objectContaining({ expandedBlockIds: [] }));
    });

    it('unrolls one instance from its chip', () => {
        renderFolded();
        runBuild.mockClear();

        fireEvent.click(screen.getAllByRole('button', { name: 'Expand 2 operations' })[0]);
        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({ expandedBlockIds: [FIRST_BLOCK_ID] }),
        );
    });

    it('counts a folded block as a visible match when the query hits its label', () => {
        renderFolded();
        typeFilter('layer_a');

        expect(screen.getByText('2 matches')).toBeInTheDocument();
        expect(screen.queryByText(/\+2 inside/)).toBeNull();
    });

    it('counts buried filter matches when the query hits a member but not the label', () => {
        const operations: GraphFixtureOperation[] = [
            operation(1, 'prefix', [2]),
            operation(2, 'layer_a', [3], 'attention.py:1'),
            operation(3, 'layer_b', [4], 'mlp.py:1'),
            operation(4, 'layer_a', [5], 'attention.py:2'),
            operation(5, 'layer_b', [6], 'mlp.py:2'),
            operation(6, 'suffix', []),
        ];
        renderFolded(operations);
        typeFilter('layer_a');

        expect(screen.getByText('2 matches (+2 inside)')).toBeInTheDocument();
        expect(screen.getAllByTitle('1 filter match inside')).toHaveLength(2);
        expect(screen.getAllByText('+1')).toHaveLength(2);
    });

    it('counts an id inside a folded block, on the block that holds it', () => {
        renderFolded();
        typeFilter('5');

        expect(screen.getByText('1 matches (+1 inside)')).toBeInTheDocument();
        const holder = within(renderedNode(SECOND_BLOCK_ID) as HTMLElement);
        expect(holder.getByTitle('1 filter match inside')).toHaveTextContent('+1');
    });

    it('brings the folded block that holds a matched id into view', () => {
        renderFolded();
        typeFilter('5');
        // Off the right of the pane, so only a pan to this block puts it on the margin.
        absolutePositionById.set(SECOND_BLOCK_ID, { x: 4000, y: 600 });
        setViewport.mockClear();

        fireEvent.click(screen.getByLabelText('Next match'));

        expect(setViewport).toHaveBeenCalledTimes(1);
        expect(storeNodeRightEdge(4000)).toBeCloseTo(PANE.width - REVEAL_MARGIN_PX);
    });

    it('opens the block panel instead of the first member when a collapsed block is selected', () => {
        renderFolded();

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, FIRST_BLOCK_ID));
        });

        const panel = screen.getByLabelText('Selected block details');
        expect(panel).toHaveTextContent('layer_a + layer_b × 2');
        expect(panel).toHaveTextContent('ops 2–3 · instance 1 of 2');
        expect(screen.queryByRole('button', { name: /Memory Details/ })).toBeNull();
        expect(screen.queryByLabelText('Selected operation details')).toBeNull();
    });

    it('does not rebuild when the worker repeats the same block detections', () => {
        const operations = REPEAT_OPERATION_LIST.map((op) =>
            op.id === 1 ? withDeviceOperations(op, ['AlphaDeviceOperation', 'BetaDeviceOperation']) : op,
        );
        renderGraph(operations);
        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));
        const expandedOptions = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;

        deliver(operations, { deviceSubgraphs: expandedOptions.deviceSubgraphs });
        runBuild.mockClear();
        deliver(operations, { deviceSubgraphs: expandedOptions.deviceSubgraphs });

        expect(runBuild).not.toHaveBeenCalled();
    });

    it('drops a member device-op expansion when that instance is folded', () => {
        const operations = REPEAT_OPERATION_LIST.map((op) =>
            op.id === 2
                ? withDeviceOperations(op, ['AlphaDeviceOperation', 'BetaDeviceOperation', 'GammaDeviceOperation'])
                : op,
        );
        renderFolded(operations);

        fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));
        const unrolled = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        deliver(operations, { expandedBlockIds: unrolled.expandedBlockIds });

        fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));
        const withSubgraph = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        expect(withSubgraph.deviceSubgraphs).toHaveLength(1);
        expect(withSubgraph.deviceSubgraphs[0].operationId).toBe(2);

        runBuild.mockClear();
        fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({ deviceSubgraphs: [], expandedBlockIds: [] }),
        );
    });

    it('folds that instance when an unrolled member is double-clicked', () => {
        renderFolded();
        fireEvent.click(screen.getAllByRole('button', { name: 'Expand 2 operations' })[0]);
        const unrolled = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: unrolled.expandedBlockIds });

        runBuild.mockClear();
        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(expect.objectContaining({ expandedBlockIds: [] }));
    });

    it('keeps the fold decision and the expansions when deallocate hiding changes', () => {
        // #1977 dropped both here, on the grounds that re-running detection would
        // leave the held ids naming nothing. Sometimes it does — see the renaming
        // fixture two tests below — but an id that survives keeps its state, and
        // dropping the decision outright cost a reader their collapse, and their
        // open device operations, on an unrelated filter. #2015
        const operations = REPEAT_OPERATION_LIST.map((op) =>
            op.id === 2
                ? withDeviceOperations(op, ['AlphaDeviceOperation', 'BetaDeviceOperation', 'GammaDeviceOperation'])
                : op,
        );
        renderFolded(operations);

        fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));
        const unrolled = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        deliver(operations, { expandedBlockIds: unrolled.expandedBlockIds });

        fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));
        expect((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).deviceSubgraphs).toHaveLength(1);

        runBuild.mockClear();
        fireEvent.click(screen.getByLabelText('Hide deallocate ops'));

        const rebuilt = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        expect(rebuilt.hideDeallocate).toBe(false);
        expect(rebuilt.expandedBlockIds).toEqual(unrolled.expandedBlockIds);
        expect(rebuilt.deviceSubgraphs).toHaveLength(1);
    });

    it('keeps a fold-all across a deallocate toggle', () => {
        // The reported case: everything collapsed, an unrelated filter flipped, and
        // the graph came back fully unrolled. A fold-all is the one decision that
        // cannot go stale — `[]` names no instance at all. #2015
        renderFolded();
        runBuild.mockClear();

        fireEvent.click(screen.getByLabelText('Hide deallocate ops'));

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({ hideDeallocate: false, expandedBlockIds: [] }),
        );
    });

    it('unrolls the instance that contains the operation the URL names', () => {
        const { rerender } = renderFolded();
        runBuild.mockClear();

        rerender(graphElement(REPEAT_OPERATION_LIST, undefined, 3));

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({ expandedBlockIds: [FIRST_BLOCK_ID] }),
        );
    });

    // Deallocate first in each repeating unit, so hiding it changes every span's
    // first member and therefore every instance id. Nothing else in this file
    // contains a deallocate op, which is why the plumbing tests above cannot see
    // what a real toggle does to detection. #2015
    const RENAMING_OPERATION_LIST: GraphFixtureOperation[] = [
        operation(1, 'ttnn.embedding', [2]),
        operation(2, 'ttnn.deallocate', [3]),
        operation(3, 'ttnn.linear', [4]),
        operation(4, 'ttnn.relu', [5]),
        operation(5, 'ttnn.deallocate', [6]),
        operation(6, 'ttnn.linear', [7]),
        operation(7, 'ttnn.relu', [8]),
        operation(8, 'ttnn.deallocate', [9]),
        operation(9, 'ttnn.linear', [10]),
        operation(10, 'ttnn.relu', [11]),
        operation(11, 'ttnn.softmax', []),
    ];

    it('keeps an unrolled graph unrolled when the rebuild renames every instance', () => {
        // The mirror of the reported bug, and the one the fold-set cannot express by
        // id: "Collapse all" is `[]` and names nothing, while "Expand all" is a list, so
        // only it can be lost. Every id here changes across the filter, every held
        // id misses, and a miss reads as folded — so this came back fully folded,
        // the opposite of the reader's last instruction. #2015
        // Collapse first: from the unrolled default the decision is still `null`, which
        // survives any rebuild by itself. The bug needs an explicit set naming every
        // instance, which is what Collapse all then Expand all produces.
        renderFolded(RENAMING_OPERATION_LIST);
        fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));
        const unrolled = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
        expect(unrolled).toEqual(expect.arrayContaining(['block:3', 'block:6', 'block:9']));

        runBuild.mockClear();
        // The post-toggle build: same operations, deallocates shown, so the detector
        // returns the same three instances under different ids.
        deliver(RENAMING_OPERATION_LIST, { hideDeallocate: false, expandedBlockIds: unrolled });

        const carried = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
        expect(carried).toEqual(expect.arrayContaining(['block:2', 'block:5', 'block:8']));
        // And the toolbar agrees the graph is unrolled: Expand all is what goes
        // disabled when every detected instance is open.
        expect(screen.getByRole('button', { name: 'Expand all repeats' })).toBeDisabled();
    });

    it('costs one extra build and one wrong frame when instances are renamed', () => {
        // Documents a known limitation rather than asserting the ideal. The
        // carry-forward corrects the decision in `onBuilt`, which is *after* the
        // build carrying the stale ids has already been committed — so the reader
        // gets one frame of the folded graph before the corrected one lands, and
        // pays two layouts.
        //
        // The clean fix is to make unroll-all nameless, the way fold-all is `[]`.
        // It cannot be a sentinel mapping to `undefined` on the wire, because
        // `opGraphBuilder.ts:164` folds a weight fan on `!expandedBlocks.has(id)`
        // with no `hasFoldDecision` guard — so `undefined` would fold every open
        // fan. The two sets need separating in the build options first, which is a
        // protocol change. Tracked separately; this test flips when it lands. #2017
        renderFolded(RENAMING_OPERATION_LIST);
        fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));
        const unrolled = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;

        runBuild.mockClear();
        deliver(RENAMING_OPERATION_LIST, { hideDeallocate: false, expandedBlockIds: unrolled });

        // The frame the reader actually sees first: folded, because every held id
        // missed. Five nodes rather than the eleven of the unrolled graph.
        expect(lastFlowRender().nodes).toHaveLength(5);
        // And one more build, which converges on the right graph.
        expect(runBuild).toHaveBeenCalledTimes(1);
    });

    it('does not turn a partial fold into an unroll-all when instances are renamed', () => {
        // The carry-forward applies to one decision only. A reader who unrolled some
        // instances chose those specific ones, so a rebuild must not read that as
        // "unroll everything" — the ids that survive keep their state and nothing
        // else is invented.
        renderFolded(RENAMING_OPERATION_LIST);
        fireEvent.click(screen.getAllByRole('button', { name: 'Expand 2 operations' })[0]);
        const partial = (runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds;
        expect(partial).toHaveLength(1);

        runBuild.mockClear();
        deliver(RENAMING_OPERATION_LIST, { hideDeallocate: false, expandedBlockIds: partial });

        // Untouched, which is visible as the absence of a rebuild: the carry-forward
        // returns the same set by reference for every decision but unroll-all, so a
        // partial fold cannot even provoke a spurious layout.
        expect(runBuild).not.toHaveBeenCalled();
    });

    it('keeps the fold decision when weight-load collapsing is toggled', () => {
        // A regression pin, not evidence: this path never dropped the decision and
        // never could have needed to. Detection is keyed on
        // `${sourceVersion}:${hideDeallocate}:${grouping}` in the layout worker, so
        // weight-load collapsing never reaches the detector and cannot rename an
        // instance — measured: the same ids either side of the switch.
        renderFolded();
        runBuild.mockClear();

        fireEvent.click(screen.getByLabelText('Collapse weight loads'));

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({ collapseWeightLoads: false, expandedBlockIds: [] }),
        );
    });

    it('keeps the fold decision when the operation range narrows', () => {
        // A range change replaces the node set outright, which is a stronger rebuild
        // than the weight-load filter. Asserting the option alone would pass even if the prop
        // were ignored, so the narrowing is pinned too: the view must have re-derived
        // a shorter source *and* kept the fold.
        const { rerender } = renderFolded();
        const wholeGraph = harness.sourceOperations?.length ?? 0;
        expect(wholeGraph).toBe(REPEAT_OPERATION_LIST.length);
        runBuild.mockClear();

        const narrowed = REPEAT_OPERATION_LIST.slice(0, 5);
        rerender(graphElement(narrowed));
        // The narrowed graph, delivered, so detection really re-runs against it.
        deliver(narrowed, { expandedBlockIds: [] });

        expect(harness.sourceOperations).toHaveLength(narrowed.length);
        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(expect.objectContaining({ expandedBlockIds: [] }));
    });

    it('forgets unrolled instances when the profiler report changes', () => {
        renderFolded();
        fireEvent.click(screen.getByRole('button', { name: 'Expand all repeats' }));
        expect((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds).toHaveLength(2);

        runBuild.mockClear();
        act(() => {
            getDefaultStore().set(activeProfilerReportAtom, {
                path: '/reports/resnet50',
                reportName: 'resnet50',
            } as ReportFolder);
        });

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(expect.objectContaining({ expandedBlockIds: undefined }));
    });

    // No repeated subgraph anywhere in this chain, but two spans whose op names say
    // exactly what they are. It is the case repetition structurally cannot reach. #1976
    const LAYER_OPERATION_LIST: GraphFixtureOperation[] = [
        operation(1, 'ttnn.linear', [2]),
        operation(2, 'ttnn.transformer.scaled_dot_product_attention', [3]),
        operation(3, 'ttnn.layer_norm', [4]),
        operation(4, 'ttnn.linear', [5]),
        operation(5, 'ttnn.gelu', [6]),
        operation(6, 'ttnn.layer_norm', []),
    ];

    it('keeps layers collapsed when deallocate hiding is toggled', () => {
        // The reported path exactly: pick Layers — which folds what it detects —
        // then flip an unrelated filter. Both halves of the complaint followed from
        // the reset: nothing stayed collapsed, and Layers could not re-collapse it
        // because re-picking the active mode is deliberately not a second ask
        // (#1977), so recovering meant a round trip through Repeats. #2015
        renderGraph(LAYER_OPERATION_LIST);
        fireEvent.click(screen.getByRole('button', { name: 'Group by layers' }));
        const folded = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        expect(folded).toEqual(expect.objectContaining({ grouping: OpGraphGrouping.LAYERS, expandedBlockIds: [] }));
        deliver(LAYER_OPERATION_LIST, { grouping: OpGraphGrouping.LAYERS, expandedBlockIds: [] });

        runBuild.mockClear();
        fireEvent.click(screen.getByLabelText('Hide deallocate ops'));

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({
                grouping: OpGraphGrouping.LAYERS,
                hideDeallocate: false,
                expandedBlockIds: [],
            }),
        );
    });

    it('finds nothing to fold by repetition in a graph with no repeats', () => {
        renderGraph(LAYER_OPERATION_LIST);

        expect(screen.getByText('no repeats detected')).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Collapse all repeats' })).toBeNull();
    });

    it('asks the worker for layer grouping when the mode changes', () => {
        renderGraph(LAYER_OPERATION_LIST);
        runBuild.mockClear();

        fireEvent.click(screen.getByRole('button', { name: 'Group by layers' }));

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(expect.objectContaining({ grouping: OpGraphGrouping.LAYERS }));
    });

    it('folds semantic spans the repeat scan could not see', () => {
        renderGraph(LAYER_OPERATION_LIST);
        fireEvent.click(screen.getByRole('button', { name: 'Group by layers' }));
        deliver(LAYER_OPERATION_LIST, { grouping: OpGraphGrouping.LAYERS, expandedBlockIds: [] });

        expect(lastFlowRender().nodes.map((node) => node.id)).toEqual(['layer:attention:1', 'layer:feedForward:4']);
        expect(screen.getByRole('button', { name: 'Group by layers' })).toHaveAttribute('aria-pressed', 'true');
    });

    it('applies the grouping the moment it is picked', () => {
        // Leaving the graph unrolled here made the control look broken: both modes
        // rendered identically and the difference only showed after a separate Collapse.
        // #1977 governs how a report *opens*; clicking a mode is the ask. #1976
        renderGraph(LAYER_OPERATION_LIST);
        runBuild.mockClear();

        fireEvent.click(screen.getByRole('button', { name: 'Group by layers' }));

        expect(runBuild.mock.calls.at(-1)?.[0]).toEqual(
            expect.objectContaining({ grouping: OpGraphGrouping.LAYERS, expandedBlockIds: [] }),
        );
    });

    it('does nothing when the grouping already in use is clicked', () => {
        // Picking a mode applies it, but re-picking the mode already in use is not a
        // second ask. It went through the same path, and from the unrolled default that
        // path folds everything — so clicking the button that was already active folded
        // the graph, which is the Collapse button's job and nobody else's.
        renderGraph(LAYER_OPERATION_LIST);
        runBuild.mockClear();

        fireEvent.click(screen.getByRole('button', { name: 'Group by repeats' }));

        expect(runBuild).not.toHaveBeenCalled();
    });

    it("discards the other detector's instance ids when the grouping changes", () => {
        // A kept fold decision would name blocks that do not exist in the new mode.
        renderFolded();
        fireEvent.click(screen.getAllByRole('button', { name: 'Expand 2 operations' })[0]);
        const unrolled = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        expect(unrolled.expandedBlockIds).toEqual([FIRST_BLOCK_ID]);

        runBuild.mockClear();
        fireEvent.click(screen.getByRole('button', { name: 'Group by layers' }));

        expect((runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions).expandedBlockIds).toEqual([]);
    });

    it('shows how many blocks the active detector found', () => {
        // The two strategies are compared by switching, not by folding each and
        // counting nodes on screen.
        renderGraph(REPEAT_OPERATION_LIST);

        expect(screen.getByRole('button', { name: 'Group by repeats' })).toHaveTextContent('Repeats (2)');
        expect(screen.getByRole('button', { name: 'Group by layers' })).toHaveTextContent('Layers');
        expect(screen.getByRole('button', { name: 'Group by layers' })).not.toHaveTextContent('(');
    });

    it('keeps the selection on a folded block when the selected op is a non-first member', () => {
        renderFolded();
        fireEvent.click(screen.getAllByRole('button', { name: 'Expand 2 operations' })[0]);
        const unrolled = runBuild.mock.calls.at(-1)?.[0] as OpGraphBuildOptions;
        deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: unrolled.expandedBlockIds });

        act(() => {
            harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });
        expect(screen.getByLabelText('Selected operation details')).toHaveTextContent('layer_b');

        act(() => {
            harness.onNodeDoubleClick?.(null, nodeById(lastFlowRender().nodes, '3'));
        });
        deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: [] });

        expect(screen.getByLabelText('Selected block details')).toHaveTextContent('layer_a + layer_b × 2');
        expect(hasClass(nodeById(lastFlowRender().nodes, FIRST_BLOCK_ID), 'op-graph-node-selected')).toBe(true);
        expect(hasClass(nodeById(lastFlowRender().nodes, '1'), 'op-graph-node-selected')).toBe(false);
    });

    describe('perf colours against folded block totals', () => {
        // A folded block draws its members' sum, so the ramp spans past any single op.
        const REPEAT_PERF_ROWS = perfRowsFor(REPEAT_OPERATION_LIST);
        const drawnColor = (nodeId: string) =>
            asRenderedColor(String(perfColorOf(nodeById(lastFlowRender().nodes, nodeId))));
        const listSwatch = (title: string) => slowestRow(title).querySelector<HTMLElement>('.op-graph-hot-ops-swatch');

        const renderFoldedWithPerf = () => {
            renderGraph(REPEAT_OPERATION_LIST, REPEAT_PERF_ROWS);
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: [] });
        };

        it('gives the selected op the colour its node is drawn in', () => {
            renderFoldedWithPerf();
            enableOverlay();

            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, '6'));
            });

            const metric = screen.getByText('Kernel duration').nextElementSibling as HTMLElement;
            const swatch = metric.querySelector<HTMLElement>('.perf-overlay-op-metric-swatch');
            expect(swatch?.style.backgroundColor).toBe(drawnColor('6'));
        });

        it('gives a hovered block the total the panel shows, not its first member', () => {
            renderFoldedWithPerf();
            enableOverlay();

            hoverNode(FIRST_BLOCK_ID);

            // Layers 2 and 3 at 20 and 30 µs, of 210 µs across the six ops; op 3 is the fourth slowest.
            const chip = document.querySelector<HTMLElement>('.op-graph-perf-hover');
            expect(chip).toHaveTextContent(
                `${formatDuration(50_000)} across 2 ops · slowest op #4 of 6 · 23.8% of total`,
            );

            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, FIRST_BLOCK_ID));
            });
            expect(screen.getByText('Kernel duration').nextElementSibling).toHaveTextContent(formatDuration(50_000));
        });

        it('says no perf data on the hover and in the panel for a block none of whose members has any', () => {
            // Only the prefix and suffix have rows, so the overlay is ready and both blocks are unmapped.
            renderGraph(
                REPEAT_OPERATION_LIST,
                REPEAT_PERF_ROWS.filter((row) => row.id === 1 || row.id === 6),
            );
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: [] });
            enableOverlay();

            hoverNode(FIRST_BLOCK_ID);
            expect(document.querySelector('.op-graph-perf-hover')).toHaveTextContent(NO_PERF_DATA_LABEL);

            act(() => {
                harness.onNodeClick?.(null, nodeById(lastFlowRender().nodes, FIRST_BLOCK_ID));
            });
            expect(screen.getByText('Kernel duration').nextElementSibling).toHaveTextContent(NO_PERF_DATA_LABEL);
        });

        it('ranks a hovered block as its slowest-operations badge does', () => {
            renderFoldedWithPerf();
            enableOverlay();
            enableHotOpsMarking();

            hoverNode(FIRST_BLOCK_ID);

            expect(hotRankOf(FIRST_BLOCK_ID)).toBe(4);
            expect(document.querySelector('.op-graph-perf-hover')).toHaveTextContent('slowest op #4 of 6');
        });

        it("unrolls the block a row's op is folded into, and leads to the op itself (#2086)", () => {
            renderFoldedWithPerf();
            enableOverlay();
            fireEvent.click(hotOpsSwitch());
            runBuild.mockClear();

            fireEvent.click(slowestRow('3 layer_b'));

            const asked = lastAskedExpandedIds();
            // The one-op fan decision rides along for any op, and stays inert for one no fan can hold.
            expect(asked).toHaveLength(2);
            expect(asked).toEqual(expect.arrayContaining([FIRST_BLOCK_ID, 'weights:3']));
            expect(slowestRow('3 layer_b')).toHaveAttribute('aria-current', 'true');
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: asked });

            const node = nodeById(lastFlowRender().nodes, '3');
            expect(node.selected).toBe(true);
            // Marked alone: the ring answers "which op did the row lead to", not "what did the unroll open".
            expect(hasClass(node, REVEALED_NODE_CLASS)).toBe(true);
            expect(hasClass(nodeById(lastFlowRender().nodes, '2'), REVEALED_NODE_CLASS)).toBe(false);
            expect(screen.getByRole('heading', { name: '3 layer_b' })).toBeInTheDocument();
            expect(screen.queryByLabelText('Selected block details')).toBeNull();
            // Op 3's own 30 µs rather than its block's sum, and the row's swatch is its own node's bar.
            expect(screen.getByText('Kernel duration').nextElementSibling).toHaveTextContent(formatDuration(30_000));
            expect(listSwatch('3 layer_b')?.style.backgroundColor).toBe(drawnColor('3'));
            expect(nodeById(lastFlowRender().nodes, SECOND_BLOCK_ID)).toBeDefined();
        });

        it('pans the op the unroll produces into view, clear of the side column', () => {
            renderFoldedWithPerf();
            fireEvent.click(hotOpsSwitch());
            // The block sits at pane x 750, in the column's band from 700. The unroll keeps its
            // first member there, so op 3 lands behind the column unless the reveal moves it.
            absolutePositionById.set(FIRST_BLOCK_ID, { x: 1500, y: 600 });
            setViewport.mockClear();
            fireEvent.click(slowestRow('3 layer_b'));

            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: lastAskedExpandedIds() });

            // Once, after the build: a pan at the click would aim at the layout being replaced.
            expect(setViewport).toHaveBeenCalledTimes(1);
            const [viewport] = setViewport.mock.calls[0] as unknown as [{ x: number; zoom: number }];
            // Exactly on the margin, which only the anchor holding op 3 behind the column produces.
            expect(paneRightEdge('3', viewport)).toBeCloseTo(PANE.width - SIDE_WIDTH - REVEAL_MARGIN_PX);
        });

        it('leads to the latest of two rows clicked before the rebuild lands', () => {
            // The first click's unroll makes op 2 read as drawn, but its node only arrives with the rebuild.
            renderFoldedWithPerf();
            fireEvent.click(hotOpsSwitch());
            setViewport.mockClear();

            fireEvent.click(slowestRow('3 layer_b'));
            fireEvent.click(slowestRow('2 layer_a'));
            expect(setViewport).not.toHaveBeenCalled();
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: lastAskedExpandedIds() });

            const { nodes } = lastFlowRender();
            expect(nodeById(nodes, '2').selected).toBe(true);
            expect(hasClass(nodeById(nodes, '2'), REVEALED_NODE_CLASS)).toBe(true);
            expect(hasClass(nodeById(nodes, '3'), REVEALED_NODE_CLASS)).toBe(false);
            expect(screen.getByRole('heading', { name: '2 layer_a' })).toBeInTheDocument();
            expect(setViewport).toHaveBeenCalledTimes(1);
        });

        it('unrolls both blocks for rows in two of them clicked before the rebuild lands', () => {
            renderFoldedWithPerf();
            fireEvent.click(hotOpsSwitch());
            setViewport.mockClear();

            fireEvent.click(slowestRow('3 layer_b'));
            fireEvent.click(slowestRow('5 layer_b'));
            const asked = lastAskedExpandedIds();
            expect(asked).toEqual(expect.arrayContaining([FIRST_BLOCK_ID, SECOND_BLOCK_ID]));
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: asked });

            const { nodes } = lastFlowRender();
            expect(nodes.filter((node) => node.selected).map((node) => node.id)).toEqual(['5']);
            expect(hasClass(nodeById(nodes, '5'), REVEALED_NODE_CLASS)).toBe(true);
            expect(hasClass(nodeById(nodes, '3'), REVEALED_NODE_CLASS)).toBe(false);
            expect(screen.getByRole('heading', { name: '5 layer_b' })).toBeInTheDocument();
            expect(setViewport).toHaveBeenCalledTimes(1);
        });

        it('leads to a row clicked while a pill unroll is pending, not to what the unroll opens', () => {
            // The pill armed its own reveal first, and the reader's latest ask wins, as between two rows.
            renderFoldedWithPerf();
            fireEvent.click(hotOpsSwitch());
            setViewport.mockClear();

            fireEvent.click(screen.getAllByRole('button', { name: 'Expand 2 operations' })[1]);
            expect(lastAskedExpandedIds()).toEqual([SECOND_BLOCK_ID]);
            fireEvent.click(slowestRow('6 suffix'));
            expect(setViewport).not.toHaveBeenCalled();
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: lastAskedExpandedIds() });

            const { nodes } = lastFlowRender();
            expect(nodeById(nodes, '6').selected).toBe(true);
            expect(hasClass(nodeById(nodes, '6'), REVEALED_NODE_CLASS)).toBe(true);
            expect(hasClass(nodeById(nodes, '4'), REVEALED_NODE_CLASS)).toBe(false);
            expect(hasClass(nodeById(nodes, '5'), REVEALED_NODE_CLASS)).toBe(false);
            expect(screen.getByRole('heading', { name: '6 suffix' })).toBeInTheDocument();
            expect(setViewport).toHaveBeenCalledTimes(1);
        });

        it('leaves focus alone when a row unrolls the block around its op', () => {
            renderFoldedWithPerf();
            fireEvent.click(hotOpsSwitch());

            fireEvent.click(slowestRow('3 layer_b'));
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: lastAskedExpandedIds() });
            nextFrame();

            expect(renderedNode(FIRST_BLOCK_ID)).toBeNull();
            expect(document.activeElement).toBe(document.body);
        });

        it('selects a row whose op has a node of its own without unrolling anything', () => {
            renderFoldedWithPerf();
            fireEvent.click(hotOpsSwitch());
            runBuild.mockClear();

            fireEvent.click(slowestRow('6 suffix'));

            expect(runBuild).not.toHaveBeenCalled();
            expect(nodeById(lastFlowRender().nodes, '6').selected).toBe(true);
        });

        it('selects a row whose op sits in an unrolled block without folding it', () => {
            // Only a folded owner is opened: toggling whichever owner it found would fold the
            // block around the very op the row names.
            renderGraph(REPEAT_OPERATION_LIST, REPEAT_PERF_ROWS);
            fireEvent.click(hotOpsSwitch());
            runBuild.mockClear();

            fireEvent.click(slowestRow('3 layer_b'));

            expect(runBuild).not.toHaveBeenCalled();
            expect(nodeById(lastFlowRender().nodes, '3').selected).toBe(true);
        });

        it("badges a folded block with its slowest listed member's rank (#2085)", () => {
            renderFoldedWithPerf();
            fireEvent.click(hotOpsSwitch());

            fireEvent.click(markSwitch());

            // Op N takes N × 10 µs: op 6 ranks 1, and the blocks hold ops 2–3 and 4–5.
            expect(hotRankOf('6')).toBe(1);
            expect(hotRankOf(SECOND_BLOCK_ID)).toBe(2);
            expect(hotRankOf(FIRST_BLOCK_ID)).toBe(4);
            // Drawn on the blocks too, beside the two ops left unfolded.
            expect(hotRankBadges().sort()).toEqual(['1', '2', '4', '6']);
        });

        it("keeps the filter's buried count beside the rank on a block (#2085)", () => {
            // Members named apart from the label, so the filter finds them only inside the blocks.
            const buriedOperations: GraphFixtureOperation[] = [
                operation(1, 'prefix', [2]),
                operation(2, 'layer_a', [3], 'attention.py:1'),
                operation(3, 'layer_b', [4], 'mlp.py:1'),
                operation(4, 'layer_a', [5], 'attention.py:2'),
                operation(5, 'layer_b', [6], 'mlp.py:2'),
                operation(6, 'suffix', []),
            ];
            renderGraph(buriedOperations, REPEAT_PERF_ROWS);
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(buriedOperations, { expandedBlockIds: [] });
            enableHotOpsMarking();

            typeFilter('layer_a');

            const block = nodeById(lastFlowRender().nodes, FIRST_BLOCK_ID);
            expect(block.data.buriedMatchCount).toBe(1);
            expect(block.data.hotRank).toBe(4);
            const drawn = within(renderedNode(FIRST_BLOCK_ID) as HTMLElement);
            expect(drawn.getByText('+1')).toBeInTheDocument();
            expect(drawn.getByLabelText(`${HOT_OPS_TITLE}: rank 4`)).toHaveTextContent('4');
        });

        it("badges a block '–' when its listed members have no perf data (#2085)", () => {
            renderGraph(
                REPEAT_OPERATION_LIST,
                REPEAT_PERF_ROWS.filter((row) => row.id !== 2 && row.id !== 3),
            );
            fireEvent.click(screen.getByRole('button', { name: 'Collapse all repeats' }));
            deliver(REPEAT_OPERATION_LIST, { expandedBlockIds: [] });
            enableHotOpsMarking();

            fireEvent.click(listControl('Hide ops without perf data'));

            expect(nodeById(lastFlowRender().nodes, FIRST_BLOCK_ID).data.hotRank).toBeNull();
            expect(
                within(renderedNode(FIRST_BLOCK_ID) as HTMLElement).getByLabelText('Slowest operations: No perf data'),
            ).toHaveTextContent(HOT_OPS_NO_RANK_LABEL);
        });

        it('keeps the list swatches the same whether or not the bars are drawn', () => {
            renderFoldedWithPerf();
            fireEvent.click(hotOpsSwitch());
            const withoutBars = listSwatch('6 suffix')?.style.backgroundColor;

            enableOverlay();

            expect(withoutBars).toBe(drawnColor('6'));
            expect(listSwatch('6 suffix')?.style.backgroundColor).toBe(withoutBars);
        });
    });

    describe('keyboard focus on the block buttons (#2466)', () => {
        beforeEach(ignoreFocusOnUnfocusable);

        it('hands focus from Expand all to Collapse all', () => {
            renderFolded();

            pressEnterOnBlueprintButton(blockButton(OpGraphBlockAction.EXPAND));

            expect(lastAskedExpandedIds()).toHaveLength(2);
            expect(blockButton(OpGraphBlockAction.EXPAND)).toBeDisabled();
            expect(blockButton(OpGraphBlockAction.COLLAPSE)).toHaveFocus();
        });
    });
});

describe('OperationGraphReactFlow toolbar focus through a build (#2466)', () => {
    beforeEach(ignoreFocusOnUnfocusable);

    // Space on the switch, and a build past the spinner delay that has taken focus off it.
    const toggleThroughSlowBuild = () => {
        renderGraph();
        runBuild.mockClear();
        pressSpaceOn(hideDeallocateSwitch());
        expect(runBuild).toHaveBeenLastCalledWith(expect.objectContaining({ hideDeallocate: false }));
        startBuild();
        expect(hideDeallocateSwitch()).toBeDisabled();
        dropFocusFromUnfocusable();
        expect(document.body).toHaveFocus();
    };

    it('gives focus back when the build ends without a graph', () => {
        toggleThroughSlowBuild();

        act(() => {
            harness.setIsBuilding?.(false);
        });

        expect(hideDeallocateSwitch()).toHaveFocus();
    });

    it('leaves focus on a node the reader moved to during the build', () => {
        toggleThroughSlowBuild();
        const node = renderedNode('3') as HTMLElement;
        act(() => {
            node.focus();
        });

        replyWith(harness.sourceOperations ?? sourceFor(OPERATION_LIST));

        expect(node).toHaveFocus();
    });
});

// An expand's detail is fetched when it is asked for, so a rebuild something else asked for
// can commit before the one that draws it. The anchor waits for the right one. #2460
describe('an expand still waiting on its detail', () => {
    const operations = OPERATION_LIST.map((op) =>
        op.id === 3 ? withDeviceOperations(op, ['head()', 'body()', 'tail()']) : op,
    );
    const subgraph = deviceSubgraphOf(operations[2]);

    it('keeps its viewport anchor through a rebuild something else asked for', () => {
        const get = vi.spyOn(axiosInstance, 'get').mockReturnValue(new Promise(() => {}));
        try {
            renderGraph(operations);
            queryClient.removeQueries({ queryKey: [OPERATION_DETAIL_QUERY_KEY] });
            absolutePositionById.set('3', { x: 100 / PANNED_ZOOM, y: 100 / PANNED_ZOOM });
            setViewport.mockClear();

            fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));
            fireEvent.click(hideDeallocateSwitch());
            replyWith(harness.sourceOperations ?? sourceFor(operations));

            expect(setViewport).not.toHaveBeenCalled();

            act(() => {
                queryClient.setQueryData(operationDetailQueryOptions(3, null).queryKey, detailFor(operations[2]));
            });
            rebuildWith(operations, subgraph === null ? [] : [subgraph]);

            expect(setViewport).toHaveBeenCalledTimes(1);
        } finally {
            get.mockRestore();
        }
    });
    it('drops the anchor of an expand whose detail failed, rather than spending it on a later rebuild', async () => {
        const get = vi.spyOn(axiosInstance, 'get').mockRejectedValue(new Error('detail unreadable'));
        try {
            renderGraph(operations);
            queryClient.removeQueries({ queryKey: [OPERATION_DETAIL_QUERY_KEY] });
            absolutePositionById.set('3', { x: 100 / PANNED_ZOOM, y: 100 / PANNED_ZOOM });
            setViewport.mockClear();

            fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));
            expect(screen.getByRole('button', { name: 'Loading 3 device operations' })).toBeInTheDocument();
            // Past the detail's own retry backoff, so its last attempt has failed.
            await act(() => vi.advanceTimersByTimeAsync(1000));
            expect(screen.getByRole('button', { name: 'Show 3 device operations' })).toBeInTheDocument();

            fireEvent.click(hideDeallocateSwitch());
            replyWith(harness.sourceOperations ?? sourceFor(operations));

            expect(setViewport).not.toHaveBeenCalled();
        } finally {
            get.mockRestore();
        }
    });
});
