// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { RefObject, useEffect, useState } from 'react';

// jsdom has none, so the eager path is load-bearing for the test suite as well as old browsers.
const isIntersectionObserverSupported = () => typeof IntersectionObserver === 'function';

/**
 * True once the element has come within `marginPx` of the viewport, and true from then on. True at
 * once where IntersectionObserver is unavailable, so callers render eagerly there.
 */
export function useNearViewport(ref: RefObject<Element | null>, marginPx: number): boolean {
    const [isNear, setIsNear] = useState(() => !isIntersectionObserverSupported());

    useEffect(() => {
        const element = ref.current;

        // Written as a positive guard because that is the shape `compat/compat` recognises.
        if (!isNear && element && typeof IntersectionObserver === 'function') {
            const observer = new IntersectionObserver(
                (entries) => {
                    if (entries.some((entry) => entry.isIntersecting)) {
                        setIsNear(true);
                        observer.disconnect();
                    }
                },
                { rootMargin: `${marginPx}px 0px` },
            );

            observer.observe(element);

            return () => observer.disconnect();
        }

        return undefined;
    }, [isNear, marginPx, ref]);

    return isNear;
}
