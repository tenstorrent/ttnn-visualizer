// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import OperationGraphReactFlow from '../src/components/operation-graph/OperationGraphReactFlow';
import { buildOpGraph } from '../src/components/operation-graph/opGraphBuilder';
import { getDeviceNodeId } from '../src/components/operation-graph/opGraphDeviceSubgraph';
import { OpGraphWorkerMessageType } from '../src/components/operation-graph/opGraphTypes';
import Endpoints from '../src/definitions/Endpoints';
import axiosInstance from '../src/libs/axiosInstance';
import { ResizeObserverStub } from './helpers/clusterTopologyFixtures';
import { FakeOpGraphWorker, fakeOpGraphWorkers, latestFakeOpGraphWorker } from './helpers/fakeOpGraphWorker';
import { ignoreFocusOnUnfocusable } from './helpers/focusFixup';
import { detailFor, operation, summariesFor, withDeviceOperations } from './helpers/opGraphFixtures';

vi.mock('../src/libs/axiosInstance', () => ({
    default: { get: vi.fn(), post: vi.fn() },
    getOrCreateInstanceId: () => 'test-instance',
}));

// GraphTree reads no operation's captured graph until its device operations are
// expanded, and then only that operation's: the summaries carry the count the
// expander shows beforehand. #2460
const EXPANDABLE = withDeviceOperations(operation(2, 'ttnn.linear', [3]), ['AlphaOperation', 'BetaOperation']);
const SECOND_EXPANDABLE = withDeviceOperations(operation(4, 'ttnn.softmax', []), ['Gamma', 'Delta', 'Epsilon']);
const OPERATIONS = [operation(1, 'ttnn.to_layout', [2]), EXPANDABLE, operation(3, 'ttnn.relu', [4]), SECOND_EXPANDABLE];
// Records carry no captured graph, so the graph is handed none.
const RECORDS = OPERATIONS.map(({ device_operations: _graph, ...record }) => record);

const detailUrl = (id: number) => `${Endpoints.OPERATIONS_LIST}/${id}`;
const pendingDetails = new Map<string, () => void>();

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

const renderGraph = () => {
    render(
        <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
            <MemoryRouter>
                <OperationGraphReactFlow
                    operationList={RECORDS}
                    summaryById={summariesFor(OPERATIONS)}
                    isPerfReportLoaded={false}
                />
            </MemoryRouter>
        </QueryClientProvider>,
    );
    landBuild();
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
    vi.mocked(axiosInstance.get).mockImplementation(
        (url: string) =>
            new Promise((resolve) => {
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
});
