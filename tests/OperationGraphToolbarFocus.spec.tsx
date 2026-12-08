// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render } from '@testing-library/react';

import OperationGraphReactFlow from '../src/components/operation-graph/OperationGraphReactFlow';
import { buildOpGraph } from '../src/components/operation-graph/opGraphBuilder';
import {
    type OpGraphWorkerInboundMessage,
    OpGraphWorkerMessageType,
} from '../src/components/operation-graph/opGraphTypes';
import { OpGraphBlockAction } from '../src/definitions/OpGraphBlockAction';
import type { OperationDescription } from '../src/model/APIData';
import { ResizeObserverStub } from './helpers/clusterTopologyFixtures';
import { FakeOpGraphWorker, fakeOpGraphWorkers, latestFakeOpGraphWorker } from './helpers/fakeOpGraphWorker';
import { dropFocusFromUnfocusable, ignoreFocusOnUnfocusable } from './helpers/focusFixup';
import {
    blockButton,
    hideDeallocateSwitch,
    operation,
    pressEnterOnBlueprintButton,
    pressSpaceOn,
} from './helpers/opGraphFixtures';

// Matches `BUILD_SPINNER_DELAY_MS` in the layout worker hook, duplicated so changing the delay is a decision here too.
const SPINNER_DELAY_MS = 200;

const CHAIN_OPERATIONS: OperationDescription[] = [
    operation(1, 'matmul_a', [2]),
    operation(2, 'add_b', [3]),
    operation(3, 'relu_c', []),
];

// prefix → (layer_a → layer_b) × 2 → suffix, so Expand all and Collapse all are on offer.
const REPEAT_OPERATIONS: OperationDescription[] = [
    operation(1, 'prefix', [2]),
    operation(2, 'layer_a', [3]),
    operation(3, 'layer_b', [4]),
    operation(4, 'layer_a', [5]),
    operation(5, 'layer_b', [6]),
    operation(6, 'suffix', []),
];

type BuildRequest = Extract<OpGraphWorkerInboundMessage, { type: OpGraphWorkerMessageType.BUILD }>;
type SetGraphRequest = Extract<OpGraphWorkerInboundMessage, { type: OpGraphWorkerMessageType.SET_GRAPH }>;

// Only the worker thread is stood in for: the hook, its spinner timer and the builder are the real ones.
const landBuild = () => {
    const worker = latestFakeOpGraphWorker();
    const newestFirst = [...worker.posted].reverse();
    const build = newestFirst.find(
        (message): message is BuildRequest => message.type === OpGraphWorkerMessageType.BUILD,
    );
    const source = newestFirst.find(
        (message): message is SetGraphRequest => message.type === OpGraphWorkerMessageType.SET_GRAPH,
    );
    if (!build || !source) {
        throw new Error('no build requested');
    }
    const { type: _type, requestId, sourceVersion, ...options } = build;
    worker.emit({
        type: OpGraphWorkerMessageType.BUILT,
        requestId,
        sourceVersion,
        graph: buildOpGraph(source.operations, options),
    });
};

const advance = (ms: number) => {
    act(() => {
        vi.advanceTimersByTime(ms);
    });
};

const renderView = (operations: OperationDescription[]) => {
    render(
        <MemoryRouter>
            <OperationGraphReactFlow
                operationList={operations}
                isPerfReportLoaded={false}
            />
        </MemoryRouter>,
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

        landBuild();
        expect(blockButton(OpGraphBlockAction.EXPAND)).toHaveFocus();
    });
});
