// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { vi } from 'vitest';

/** A stand-in IntersectionObserver whose instances a test drives by hand: jsdom has none. */
export class IntersectionObserverStub {
    static instances: IntersectionObserverStub[] = [];

    readonly observed: Element[] = [];

    isDisconnected = false;

    constructor(
        private readonly callback: IntersectionObserverCallback,
        readonly options: IntersectionObserverInit = {},
    ) {
        IntersectionObserverStub.instances.push(this);
    }

    observe(element: Element) {
        this.observed.push(element);
    }

    disconnect() {
        this.isDisconnected = true;
    }

    /** Reports every observed element as in or out of the (margin-extended) viewport. */
    fire(isIntersecting: boolean) {
        const entries = this.observed.map((target) => ({ target, isIntersecting }) as IntersectionObserverEntry);

        this.callback(entries, this as unknown as IntersectionObserver);
    }
}

export function stubIntersectionObserver() {
    IntersectionObserverStub.instances = [];
    vi.stubGlobal('IntersectionObserver', IntersectionObserverStub);
}
