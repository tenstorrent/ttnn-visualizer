// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { type ComponentProps } from 'react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import OperationGraphReactFlow from '../src/components/operation-graph/OperationGraphReactFlow';
import { buildOpGraph } from '../src/components/operation-graph/opGraphBuilder';
import { getDeviceNodeId } from '../src/components/operation-graph/opGraphDeviceSubgraph';
import { OpGraphWorkerMessageType } from '../src/components/operation-graph/opGraphTypes';
import Endpoints from '../src/definitions/Endpoints';
import axiosInstance from '../src/libs/axiosInstance';
import { createToast } from '../src/functions/createToastNotification';
import { ResizeObserverStub } from './helpers/clusterTopologyFixtures';
import { FakeOpGraphWorker, fakeOpGraphWorkers, latestFakeOpGraphWorker } from './helpers/fakeOpGraphWorker';
import { ignoreFocusOnUnfocusable } from './helpers/focusFixup';
import { detailFor, operation, summariesFor, withDeviceOperations } from './helpers/opGraphFixtures';

vi.mock('../src/libs/axiosInstance', () => ({
    default: { get: vi.fn(), post: vi.fn() },
    getOrCreateInstanceId: () => 'test-instance',
}));

// What each device-operation expander drew, by its action, so a spec can tell whether one
// re-rendered: the expander passes its chip a fresh `onToggle` every time it renders.
const expanderRenders = vi.hoisted((): string[] => []);
vi.mock('../src/components/operation-graph/OpGraphNodeExpander', async (importOriginal) => {
    const actual = await importOriginal<typeof import('../src/components/operation-graph/OpGraphNodeExpander')>();
    const Actual = actual.default;
    const CountedExpander = (props: ComponentProps<typeof Actual>) => {
        expanderRenders.push(props.action);
        return <Actual {...props} />;
    };
    return { ...actual, default: CountedExpander };
});

vi.mock('../src/functions/createToastNotification', () => ({
    default: vi.fn(),
    createToast: vi.fn(),
    dismissToast: vi.fn(),
}));

// GraphTree reads no operation's captured graph until its device operations are
// expanded, and then only that operation's: the summaries carry the count the
// expander shows beforehand. #2460
const EXPANDABLE = withDeviceOperations(operation(2, 'ttnn.linear', [3]), ['AlphaOperation', 'BetaOperation']);
const SECOND_EXPANDABLE = withDeviceOperations(operation(4, 'ttnn.softmax', []), ['Gamma', 'Delta', 'Epsilon']);
const OPERATIONS = [operation(1, 'ttnn.to_layout', [2]), EXPANDABLE, operation(3, 'ttnn.relu', [4]), SECOND_EXPANDABLE];
// Records carry no captured graph, so the graph is handed none.
const RECORDS = OPERATIONS.map(({ device_operations: _graph, ...record }) => record);
const SUMMARIES = summariesFor(OPERATIONS);

const detailUrl = (id: number) => `${Endpoints.OPERATIONS_LIST}/${id}`;
const pendingDetails = new Map<string, () => void>();
// Answered with an error at once, each retry included.
const failingUrls = new Set<string>();

// Answers a detail request held since it was made, as the server's reply landing.
const landDetail = async (op = EXPANDABLE) => {
    await waitFor(() => expect(pendingDetails.has(detailUrl(op.id))).toBe(true));
    await act(() => {
        pendingDetails.get(detailUrl(op.id))?.();
        return Promise.resolve();
    });
};

const requestedUrls = () => vi.mocked(axiosInstance.get).mock.calls.map(([url]) => url);

const landBuild = () => {
    const worker = latestFakeOpGraphWorker();
    const { type: _type, requestId, sourceVersion, ...options } = worker.latestPosted(OpGraphWorkerMessageType.BUILD);
    worker.emit({
        type: OpGraphWorkerMessageType.BUILT,
        requestId,
        sourceVersion,
        graph: buildOpGraph(worker.latestPosted(OpGraphWorkerMessageType.SET_GRAPH).operations, options),
    });
};

const builtSubgraphIds = () =>
    latestFakeOpGraphWorker()
        .latestPosted(OpGraphWorkerMessageType.BUILD)
        .deviceSubgraphs.map((subgraph) => subgraph.operationId);

const buildCount = () =>
    latestFakeOpGraphWorker().posted.filter((message) => message.type === OpGraphWorkerMessageType.BUILD).length;

const graphElement = (queryClient: QueryClient, records = RECORDS, summaries = SUMMARIES) => (
    <QueryClientProvider client={queryClient}>
        <MemoryRouter>
            <OperationGraphReactFlow
                operationList={records}
                summaryById={summaries}
                isPerfReportLoaded={false}
            />
        </MemoryRouter>
    </QueryClientProvider>
);

const renderGraph = () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const view = render(graphElement(queryClient));
    landBuild();
    // The same client throughout, as a range change keeps the app's.
    return (records: typeof RECORDS) => view.rerender(graphElement(queryClient, records));
};

beforeEach(() => {
    fakeOpGraphWorkers.length = 0;
    vi.stubGlobal('Worker', FakeOpGraphWorker);
    vi.stubGlobal('ResizeObserver', ResizeObserverStub);
    vi.stubGlobal(
        'DOMMatrixReadOnly',
        class {
            m22 = 1;
        },
    );
    vi.mocked(axiosInstance.get).mockReset();
    pendingDetails.clear();
    failingUrls.clear();
    vi.mocked(createToast).mockClear();
    vi.mocked(axiosInstance.get).mockImplementation(
        (url: string) =>
            new Promise((resolve, reject) => {
                if (failingUrls.has(url)) {
                    reject(new Error('detail unreadable'));
                    return;
                }
                const op = OPERATIONS.find(({ id }) => detailUrl(id) === url);
                pendingDetails.set(url, () => resolve({ data: op && detailFor(op), headers: {} }));
            }),
    );
    return ignoreFocusOnUnfocusable();
});

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

describe('operation graph device operations on demand', () => {
    it('shows the summary count and requests nothing before an expand', () => {
        renderGraph();

        expect(screen.getByRole('button', { name: 'Show 2 device operations' })).toBeInTheDocument();
        expect(requestedUrls()).toEqual([]);
    });

    it('counts the frames the expand draws, Tensor:: frames included, not the listed names', () => {
        const framed = withDeviceOperations(operation(5, 'ttnn.matmul', []), [
            'Tensor::reshape',
            'AlphaOperation',
            'BetaOperation',
            'Tensor::view',
        ]);
        const summaries = summariesFor([framed]);
        const { device_operations: _graph, ...record } = framed;
        // The two counts this pins apart: the details panel lists two names.
        expect(summaries.get(framed.id)?.device_operation_names).toHaveLength(2);

        // Fed by another operation: the graph draws no operation joined to nothing.
        render(graphElement(new QueryClient(), [operation(1, 'ttnn.to_layout', [5]), record], summaries));
        landBuild();

        expect(screen.getByRole('button', { name: 'Show 4 device operations' })).toBeInTheDocument();
    });

    it('re-renders another expander only as the loading set changes', async () => {
        renderGraph();
        expanderRenders.length = 0;

        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));
        await landDetail();
        await waitFor(() => expect(builtSubgraphIds()).toEqual([EXPANDABLE.id]));
        landBuild();
        fireEvent.click(screen.getByRole('button', { name: 'Hide device operations' }));
        await waitFor(() => expect(builtSubgraphIds()).toEqual([]));
        landBuild();

        // Every expander reads the loading set, so the other one redraws as the fetch starts
        // and as it lands, and at no other step: not on the build, nor on the collapse.
        expect(expanderRenders.filter((action) => action === 'Show 3 device operations')).toHaveLength(2);
    });

    it('requests one detail on expand and draws the subgraph only once it lands', async () => {
        renderGraph();
        const buildsBefore = buildCount();

        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));

        await waitFor(() => expect(requestedUrls()).toEqual([detailUrl(EXPANDABLE.id)]));
        // Nothing to draw yet, so no layout runs for the pending expand.
        expect(buildCount()).toBe(buildsBefore);

        await landDetail();

        await waitFor(() => expect(builtSubgraphIds()).toEqual([EXPANDABLE.id]));
        landBuild();
        expect(
            document.querySelector(`.react-flow__node[data-id="${getDeviceNodeId(EXPANDABLE.id, 1)}"]`),
        ).not.toBeNull();
    });

    it('serves a re-expand from the cache, without a second request', async () => {
        renderGraph();

        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));
        await waitFor(() => expect(requestedUrls()).toEqual([detailUrl(EXPANDABLE.id)]));
        await landDetail();
        await waitFor(() => expect(builtSubgraphIds()).toEqual([EXPANDABLE.id]));
        landBuild();

        fireEvent.click(screen.getByRole('button', { name: 'Hide device operations' }));
        await waitFor(() => expect(builtSubgraphIds()).toEqual([]));
        landBuild();
        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));

        await waitFor(() => expect(builtSubgraphIds()).toEqual([EXPANDABLE.id]));
        expect(requestedUrls()).toEqual([detailUrl(EXPANDABLE.id)]);
    });

    it('runs no build for a second expand until its detail lands', async () => {
        renderGraph();
        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));
        await landDetail();
        await waitFor(() => expect(builtSubgraphIds()).toEqual([EXPANDABLE.id]));
        landBuild();
        const buildsBefore = buildCount();

        fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));

        await waitFor(() => expect(requestedUrls()).toContain(detailUrl(SECOND_EXPANDABLE.id)));
        // The drawn subgraph is unchanged while the second is in flight, so nothing relays out.
        expect(buildCount()).toBe(buildsBefore);

        await landDetail(SECOND_EXPANDABLE);

        await waitFor(() => expect(builtSubgraphIds()).toEqual([EXPANDABLE.id, SECOND_EXPANDABLE.id]));
    });

    it('marks the chip as loading, and ignores a click on it, until the detail lands', async () => {
        renderGraph();

        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));

        const loading = screen.getByRole('button', { name: 'Loading 2 device operations' });
        expect(loading).toHaveAttribute('aria-busy', 'true');
        expect(loading).toHaveAttribute('aria-disabled', 'true');
        fireEvent.click(loading);
        expect(screen.getByRole('button', { name: 'Loading 2 device operations' })).toBeInTheDocument();

        await landDetail();
        await waitFor(() => expect(builtSubgraphIds()).toEqual([EXPANDABLE.id]));
        landBuild();

        const expanded = screen.getByRole('button', { name: 'Hide device operations' });
        expect(expanded).not.toHaveAttribute('aria-busy');
        expect(expanded).not.toHaveAttribute('aria-disabled');
        expect(requestedUrls()).toEqual([detailUrl(EXPANDABLE.id)]);
    });

    it('reports a detail it cannot read, draws nothing, and retries it on the next click', async () => {
        renderGraph();
        const buildsBefore = buildCount();
        failingUrls.add(detailUrl(EXPANDABLE.id));

        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));

        await waitFor(() => expect(createToast).toHaveBeenCalledTimes(1), { timeout: 2000 });
        expect(String(vi.mocked(createToast).mock.calls[0][0])).toContain('operation 2');
        expect(screen.getByRole('button', { name: 'Show 2 device operations' })).toBeInTheDocument();
        expect(buildCount()).toBe(buildsBefore);

        failingUrls.clear();
        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));

        expect(await screen.findByRole('button', { name: 'Loading 2 device operations' })).toBeInTheDocument();
        await landDetail();
        await waitFor(() => expect(builtSubgraphIds()).toEqual([EXPANDABLE.id]));
        expect(createToast).toHaveBeenCalledTimes(1);
    });

    it('reports a failure once while another expanded detail changes', async () => {
        renderGraph();
        failingUrls.add(detailUrl(EXPANDABLE.id));

        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));
        await waitFor(() => expect(createToast).toHaveBeenCalledTimes(1), { timeout: 2000 });

        // The failed list is rebuilt as this one's detail goes from loading to drawn.
        fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));
        await landDetail(SECOND_EXPANDABLE);
        await waitFor(() => expect(builtSubgraphIds()).toEqual([SECOND_EXPANDABLE.id]));

        expect(createToast).toHaveBeenCalledTimes(1);
    });

    it('reports a retry that fails again', async () => {
        renderGraph();
        failingUrls.add(detailUrl(EXPANDABLE.id));

        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));
        await waitFor(() => expect(createToast).toHaveBeenCalledTimes(1), { timeout: 2000 });

        fireEvent.click(screen.getByRole('button', { name: 'Show 2 device operations' }));

        expect(await screen.findByRole('button', { name: 'Loading 2 device operations' })).toBeInTheDocument();
        await waitFor(() => expect(createToast).toHaveBeenCalledTimes(2), { timeout: 2000 });
        expect(screen.getByRole('button', { name: 'Show 2 device operations' })).toBeInTheDocument();
    });

    it('stops drawing an expanded operation a narrowed range leaves out, and redraws it from the cache', async () => {
        const rerenderWith = renderGraph();
        fireEvent.click(screen.getByRole('button', { name: 'Show 3 device operations' }));
        await landDetail(SECOND_EXPANDABLE);
        await waitFor(() => expect(builtSubgraphIds()).toEqual([SECOND_EXPANDABLE.id]));
        landBuild();

        rerenderWith(RECORDS.slice(0, 3));
        await waitFor(() => expect(builtSubgraphIds()).toEqual([]));
        landBuild();
        rerenderWith(RECORDS);

        await waitFor(() => expect(builtSubgraphIds()).toEqual([SECOND_EXPANDABLE.id]));
        expect(requestedUrls()).toEqual([detailUrl(SECOND_EXPANDABLE.id)]);
    });
});
