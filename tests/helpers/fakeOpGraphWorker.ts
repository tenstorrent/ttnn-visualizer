// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { act } from '@testing-library/react';
import type {
    OpGraphWorkerInboundMessage,
    OpGraphWorkerOutboundMessage,
} from '../../src/components/operation-graph/opGraphTypes';

/** Every layout worker constructed, newest last; empty it before each test. */
export const fakeOpGraphWorkers: FakeOpGraphWorker[] = [];

/** jsdom has no Worker, so this lets a spec drive the layout worker's protocol, failures included. */
export class FakeOpGraphWorker {
    onmessage: ((event: MessageEvent<OpGraphWorkerOutboundMessage>) => void) | null = null;

    onerror: ((event: unknown) => void) | null = null;

    readonly posted: OpGraphWorkerInboundMessage[] = [];

    terminated = false;

    constructor() {
        fakeOpGraphWorkers.push(this);
    }

    postMessage(message: OpGraphWorkerInboundMessage): void {
        this.posted.push(message);
    }

    terminate(): void {
        this.terminated = true;
    }

    crash(): void {
        act(() => {
            this.onerror?.(new Event('error'));
        });
    }

    emit(data: OpGraphWorkerOutboundMessage): void {
        act(() => {
            this.onmessage?.({ data } as unknown as MessageEvent<OpGraphWorkerOutboundMessage>);
        });
    }
}

export const latestFakeOpGraphWorker = (): FakeOpGraphWorker => {
    const instance = fakeOpGraphWorkers.at(-1);
    if (!instance) {
        throw new Error('worker not constructed');
    }
    return instance;
};
