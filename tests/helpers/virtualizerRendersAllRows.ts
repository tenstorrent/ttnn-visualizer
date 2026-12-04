// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { vi } from 'vitest';

// The perf table keeps a focused row mounted through it; the mock calls no range extractor.
export { defaultRangeExtractor } from '@tanstack/virtual-core';

// jsdom lays nothing out, so a real virtualiser renders no rows. Mock the module with this to
// render every item instead:
//     vi.mock('@tanstack/react-virtual', () => import('./helpers/virtualizerRendersAllRows'));
// Items sit back to back, so a table virtualised with spacer rows renders none.
const ITEM_SIZE = 30;

interface VirtualizerOptions {
    count: number;
    getItemKey?: (index: number) => string | number;
}

export const useVirtualizer = ({ count, getItemKey }: VirtualizerOptions) => ({
    getVirtualItems: () =>
        Array.from({ length: count }, (_, index) => ({
            index,
            key: getItemKey ? getItemKey(index) : index,
            start: index * ITEM_SIZE,
            end: (index + 1) * ITEM_SIZE,
            size: ITEM_SIZE,
            lane: 0,
        })),
    getTotalSize: () => count * ITEM_SIZE,
    scrollOffset: 0,
    measurementsCache: [],
    measureElement: () => {},
    scrollToIndex: vi.fn(),
});
