// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { vi } from 'vitest';

/**
 * Stubs the frame `useShowPerfTable` schedules when a chart hands the table a filter, in which it
 * resets the scroll and may move focus to the Table tab. jsdom implements neither call, so any suite
 * exercising that path needs both.
 *
 * The frame runs synchronously here, so it runs before React commits the tab switch, where a browser
 * runs it after. Moving focus does not depend on the order, since the tab titles stay mounted whichever
 * panel shows; a frame callback that needed the switched panel would.
 */
export function setUpScrollResetMocks() {
    vi.spyOn(window, 'requestAnimationFrame').mockImplementation((callback) => {
        callback(0);
        return 0;
    });
    vi.spyOn(window, 'scrollTo').mockImplementation(() => {});
}
