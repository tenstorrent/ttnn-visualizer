// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { TEST_IDS } from '../../src/definitions/TestIds';

// What Device operations' rows read, for specs that render it alone or inside the page.

// The Buffers column of each buffer row's running totals, which read CBs, Buffers, Total.
export const getRunningBufferTotals = (container: Element) =>
    [...container.querySelectorAll('.device-operation .title .memory-info')].map(
        (info) => info.children[1]?.textContent,
    );

export const getLegendRows = (container: Element) => [...container.querySelectorAll('.memory-legend-row')];

export const getLegendSizes = (container: Element) =>
    getLegendRows(container).map(
        (row) => row.querySelector(`[data-testid="${TEST_IDS.MEMORY_LEGEND_SIZE}"]`)?.textContent,
    );

// Each legend row's core count, as `x N cores`.
export const getLegendMultipliers = (container: Element) =>
    getLegendRows(container).map((row) => row.querySelector('.legend-multipliers')?.textContent);

// The peak above the rows; past 20 operations a copy below them repeats it, without the test id.
export const getPeakLoad = (container: Element) =>
    container.querySelector(`[data-testid="${TEST_IDS.PEAK_L1_MEMORY_LOAD}"]`)?.textContent;
