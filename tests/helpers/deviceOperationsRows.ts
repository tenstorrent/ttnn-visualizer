// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// What Device operations' rows read, for specs that render it alone or inside the page.

// The Buffers column of each buffer row's running totals, which read CBs, Buffers, Total.
export const getRunningBufferTotals = (container: Element) =>
    [...container.querySelectorAll('.device-operation .title .memory-info')].map(
        (info) => info.children[1]?.textContent,
    );

// Each legend row's size.
export const getLegendSizes = (container: Element) =>
    [...container.querySelectorAll('.memory-legend-row')].map((row) => row.querySelector('.nowrap')?.textContent);

// Each legend row's core count, as `x N cores`.
export const getLegendMultipliers = (container: Element) =>
    [...container.querySelectorAll('.memory-legend-row .legend-multipliers')].map((row) => row.textContent);

// The peak L1 load per core, which sits beside the rows' `.device-operations-full-render`, not inside it.
export const getPeakLoad = (container: Element) =>
    container.querySelector('.device-operations-full-render-wrap .peak-load .format-numbers')?.textContent;
