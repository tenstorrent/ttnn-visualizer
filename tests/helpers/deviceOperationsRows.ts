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

// Each peak heading's figure: the one above the rows, and past 20 operations the same heading below them.
export const getPeakLoads = (container: Element) =>
    [...container.querySelectorAll(`[data-testid="${TEST_IDS.PEAK_L1_MEMORY_LOAD}"]`)].map((peak) => peak.textContent);

export const getPeakLoad = (container: Element) => getPeakLoads(container)[0];
