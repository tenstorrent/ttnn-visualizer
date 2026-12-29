// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render } from '@testing-library/react';

import OperationGraphReactFlow from '../src/components/operation-graph/OperationGraphReactFlow';
import { buildOpGraph } from '../src/components/operation-graph/opGraphBuilder';
import { OpGraphWorkerMessageType } from '../src/components/operation-graph/opGraphTypes';
import { OpGraphBlockAction } from '../src/definitions/OpGraphBlockAction';
import { ResizeObserverStub } from './helpers/clusterTopologyFixtures';
import {
    FakeOpGraphWorker,
    SPINNER_DELAY_MS,
    fakeOpGraphWorkers,
    latestFakeOpGraphWorker,
} from './helpers/fakeOpGraphWorker';
import { dropFocusAsDisabled, dropFocusFromUnfocusable, ignoreFocusOnUnfocusable } from './helpers/focusFixup';
import {
    type GraphFixtureOperation,
    blockButton,
    hideDeallocateSwitch,
    operation,
    pressEnterOnBlueprintButton,
    pressSpaceOn,
    queryClientWithDetails,
    summariesFor,
} from './helpers/opGraphFixtures';

const CHAIN_OPERATIONS: GraphFixtureOperation[] = [
    operation(1, 'matmul_a', [2]),
    operation(2, 'add_b', [3]),
    operation(3, 'relu_c', []),
];

// prefix → (layer_a → layer_b) × 2 → suffix, so Expand all and Collapse all are on offer.
const REPEAT_OPERATIONS: GraphFixtureOperation[] = [
    operation(1, 'prefix', [2]),
    operation(2, 'layer_a', [3]),
    operation(3, 'layer_b', [4]),
    operation(4, 'layer_a', [5]),
    operation(5, 'layer_b', [6]),
    operation(6, 'suffix', []),
];

// Only the worker thread is stood in for: the hook, its spinner timer and the builder are the real ones.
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

const advance = (ms: number) => {
    act(() => {
        vi.advanceTimersByTime(ms);
    });
};

const renderView = (operations: GraphFixtureOperation[]) => {
    render(
        <QueryClientProvider client={queryClientWithDetails(operations)}>
            <MemoryRouter>
                <OperationGraphReactFlow
                    operationList={operations}
                    summaryById={summariesFor(operations)}
                    isPerfReportLoaded={false}
                />
            </MemoryRouter>
        </QueryClientProvider>,
    );
    landBuild();
};

beforeEach(() => {
    fakeOpGraphWorkers.length = 0;
    vi.useFakeTimers();
    vi.stubGlobal('Worker', FakeOpGraphWorker);
    // jsdom has neither, and React Flow measures its pane and nodes with both.
    vi.stubGlobal('ResizeObserver', ResizeObserverStub);
    vi.stubGlobal(
        'DOMMatrixReadOnly',
        class {
            m22 = 1;
        },
    );
    return ignoreFocusOnUnfocusable();
});

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
    vi.useRealTimers();
});

describe('operation graph toolbar focus through a layout build (#2466)', () => {
    it('gives focus back to the switch once a build that outran the spinner delay lands', () => {
        renderView(CHAIN_OPERATIONS);
        pressSpaceOn(hideDeallocateSwitch());

        advance(SPINNER_DELAY_MS - 1);
        expect(hideDeallocateSwitch()).toBeEnabled();
        advance(1);
        expect(hideDeallocateSwitch()).toBeDisabled();
        dropFocusFromUnfocusable();
        expect(document.body).toHaveFocus();

        landBuild();
        expect(hideDeallocateSwitch()).toBeEnabled();
        expect(hideDeallocateSwitch()).toHaveFocus();
    });

    it('leaves the switch focused and enabled through a build inside the delay', () => {
        renderView(CHAIN_OPERATIONS);
        pressSpaceOn(hideDeallocateSwitch());

        advance(SPINNER_DELAY_MS / 2);
        landBuild();
        advance(SPINNER_DELAY_MS);

        expect(hideDeallocateSwitch()).toBeEnabled();
        expect(hideDeallocateSwitch()).toHaveFocus();
    });

    it('keeps focus on the block buttons through a slow Collapse all', () => {
        renderView(REPEAT_OPERATIONS);

        pressEnterOnBlueprintButton(blockButton(OpGraphBlockAction.COLLAPSE));
        expect(blockButton(OpGraphBlockAction.EXPAND)).toHaveFocus();

        advance(SPINNER_DELAY_MS);
        expect(blockButton(OpGraphBlockAction.EXPAND)).toBeDisabled();
        dropFocusFromUnfocusable();
        expect(document.body).toHaveFocus();

        landBuild();
        expect(blockButton(OpGraphBlockAction.EXPAND)).toHaveFocus();
    });

    describe('where the browser drops focus as the control is disabled', () => {
        beforeEach(dropFocusAsDisabled);

        it('gives focus back to the switch once the build lands', () => {
            renderView(CHAIN_OPERATIONS);
            pressSpaceOn(hideDeallocateSwitch());

            advance(SPINNER_DELAY_MS);
            expect(hideDeallocateSwitch()).toBeDisabled();
            expect(document.body).toHaveFocus();

            landBuild();
            expect(hideDeallocateSwitch()).toHaveFocus();
        });
    });
});
