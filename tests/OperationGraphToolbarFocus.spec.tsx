// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { MemoryRouter } from 'react-router';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { act, cleanup, render, screen } from '@testing-library/react';

import OperationGraphReactFlow from '../src/components/operation-graph/OperationGraphReactFlow';
import { buildOpGraph } from '../src/components/operation-graph/opGraphBuilder';
import {
    type OpGraphSourceOperation,
    type OpGraphWorkerInboundMessage,
    OpGraphWorkerMessageType,
    type OpGraphWorkerOutboundMessage,
} from '../src/components/operation-graph/opGraphTypes';
import type { OperationDescription } from '../src/model/APIData';
import { ResizeObserverStub } from './helpers/clusterTopologyFixtures';
import { dropFocusFromUnfocusable, ignoreFocusOnUnfocusable } from './helpers/focusFixup';
import { operation, pressEnterOnBlueprintButton, pressSpaceOn } from './helpers/opGraphFixtures';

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

const workers: FakeWorker[] = [];

// Only the worker thread is stood in for: the hook, its spinner timer and the builder are the real ones.
class FakeWorker {
    onmessage: ((event: MessageEvent<OpGraphWorkerOutboundMessage>) => void) | null = null;

    onerror: ((event: unknown) => void) | null = null;

    operations: OpGraphSourceOperation[] = [];

    pendingBuild: BuildRequest | null = null;

    terminated = false;

    constructor() {
        workers.push(this);
    }

    postMessage(message: OpGraphWorkerInboundMessage): void {
        if (message.type === OpGraphWorkerMessageType.SET_GRAPH) {
            this.operations = message.operations;
        } else {
            this.pendingBuild = message;
        }
    }

    terminate(): void {
        this.terminated = true;
    }
}

const landBuild = () => {
    const worker = workers.at(-1);
    const request = worker?.pendingBuild;
    if (!worker || !request) {
        throw new Error('no build requested');
    }
    worker.pendingBuild = null;
    const { type: _type, requestId, sourceVersion, ...options } = request;
    const reply: OpGraphWorkerOutboundMessage = {
        type: OpGraphWorkerMessageType.BUILT,
        requestId,
        sourceVersion,
        graph: buildOpGraph(worker.operations, options),
    };
    act(() => {
        worker.onmessage?.({ data: reply } as MessageEvent<OpGraphWorkerOutboundMessage>);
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

const hideDeallocateSwitch = () => screen.getByRole('checkbox', { name: 'Hide deallocate ops' });
const blockButton = (action: 'Expand' | 'Collapse') => screen.getByRole('button', { name: `${action} all repeats` });

beforeEach(() => {
    workers.length = 0;
    vi.useFakeTimers();
    vi.stubGlobal('Worker', FakeWorker);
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

        pressEnterOnBlueprintButton(blockButton('Collapse'));
        expect(blockButton('Expand')).toHaveFocus();

        advance(SPINNER_DELAY_MS);
        expect(blockButton('Expand')).toBeDisabled();
        dropFocusFromUnfocusable();

        landBuild();
        expect(blockButton('Expand')).toHaveFocus();
    });
});
