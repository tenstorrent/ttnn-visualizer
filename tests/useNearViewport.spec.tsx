// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { useRef } from 'react';
import { act, cleanup, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { useNearViewport } from '../src/hooks/useNearViewport';
import { IntersectionObserverStub, stubIntersectionObserver } from './helpers/intersectionObserverStub';

// renderHook alone has no element to attach the ref to, so a harness renders one.
function Harness({ marginPx = 600 }: { marginPx?: number }) {
    const ref = useRef<HTMLDivElement>(null);
    const isNear = useNearViewport(ref, marginPx);

    return <div ref={ref}>{String(isNear)}</div>;
}

const onlyObserver = () => {
    expect(IntersectionObserverStub.instances).toHaveLength(1);

    return IntersectionObserverStub.instances[0];
};

afterEach(() => {
    cleanup();
    vi.unstubAllGlobals();
});

describe('useNearViewport', () => {
    it('is true at once where IntersectionObserver is unavailable', () => {
        // Set explicitly rather than relying on jsdom lacking it.
        vi.stubGlobal('IntersectionObserver', undefined);
        render(<Harness />);

        expect(screen.getByText('true')).toBeInTheDocument();
    });

    describe('with IntersectionObserver', () => {
        it('is false until the element nears the viewport, then stays true and disconnects', () => {
            stubIntersectionObserver();
            const { rerender } = render(<Harness />);
            const observer = onlyObserver();

            expect(screen.getByText('false')).toBeInTheDocument();
            expect(observer.observed).toHaveLength(1);

            act(() => observer.fire(true));

            expect(screen.getByText('true')).toBeInTheDocument();
            expect(observer.isDisconnected).toBe(true);

            rerender(<Harness />);

            expect(screen.getByText('true')).toBeInTheDocument();
            expect(IntersectionObserverStub.instances).toHaveLength(1);
        });

        it('stays false while the element is out of range', () => {
            stubIntersectionObserver();
            render(<Harness />);
            const observer = onlyObserver();

            act(() => observer.fire(false));

            expect(screen.getByText('false')).toBeInTheDocument();
            expect(observer.isDisconnected).toBe(false);
        });

        it('extends the viewport vertically by the margin', () => {
            stubIntersectionObserver();
            render(<Harness marginPx={600} />);

            expect(onlyObserver().options.rootMargin).toBe('600px 0px');
        });

        it('disconnects on unmount', () => {
            stubIntersectionObserver();
            const { unmount } = render(<Harness />);
            const observer = onlyObserver();

            unmount();

            expect(observer.isDisconnected).toBe(true);
        });
    });
});
