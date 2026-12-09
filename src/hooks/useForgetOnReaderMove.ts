// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { type MutableRefObject, useEffect } from 'react';

/** While `isActive`, a click or a focus move anywhere clears `ref`: the reader moved on, wherever focus lands. */
export default function useForgetOnReaderMove<T>(ref: MutableRefObject<T | null>, isActive: boolean): void {
    useEffect(() => {
        if (!isActive) {
            return undefined;
        }
        const forget = () => {
            ref.current = null;
        };
        document.addEventListener('pointerdown', forget, true);
        document.addEventListener('focusin', forget, true);
        return () => {
            document.removeEventListener('pointerdown', forget, true);
            document.removeEventListener('focusin', forget, true);
        };
    }, [ref, isActive]);
}
