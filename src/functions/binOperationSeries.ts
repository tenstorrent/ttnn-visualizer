// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import isValidNumber from './isValidNumber';

/** First and last operation a bar covers, both 1-based to match the chart's operation axis. */
export type OperationRange = [number, number];

export interface BinnedOperationSeries {
    x: number[];
    y: (number | null)[];
    operationRanges: OperationRange[];
}

/**
 * Operations per bar, shared by every report on a chart so their bars land on one grid and Plotly
 * can still group them side by side. 1 means every operation keeps its own bar.
 */
export const getOperationBucketSize = (maxOperationCount: number, maxColumns: number): number =>
    maxOperationCount <= maxColumns ? 1 : Math.ceil(maxOperationCount / maxColumns);

/**
 * Where on the operation axis the last bucket's nominal span ends. A short last bucket is still
 * centred on its full span so every report keeps one grid, which puts its bar past the last
 * operation; an axis ending at the operation count would cut that bar off. 0 at a bucket size of
 * 1, where a chart's own range already fits a bar per operation.
 */
export const getBinnedBarsEnd = (maxOperationCount: number, bucketSize: number): number =>
    bucketSize > 1 ? Math.ceil(maxOperationCount / bucketSize) * bucketSize + 0.5 : 0;

/**
 * Reduces an operation-indexed series to one bar per `bucketSize` consecutive operations, each the
 * MAX of its finite values. A mean would hide the one slow operation a reader is scanning for.
 *
 * Buckets sit on a fixed grid from operation 1, not split proportionally like `reduceToColumns`,
 * so a comparison report of a different length still bins onto the same x positions. A bar is
 * centred on its bucket's nominal span, so the x axis stays in operation numbers and a full-
 * resolution line drawn over the bars still lines up with them.
 */
export function binOperationSeries(values: readonly (number | null)[], bucketSize: number): BinnedOperationSeries {
    const binned: BinnedOperationSeries = { x: [], y: [], operationRanges: [] };

    if (bucketSize < 1) {
        return binned;
    }

    for (let start = 0; start < values.length; start += bucketSize) {
        const end = Math.min(values.length, start + bucketSize);
        let max: number | null = null;

        for (let index = start; index < end; index++) {
            const value = values[index];

            if (isValidNumber(value) && (max === null || value > max)) {
                max = value;
            }
        }

        binned.x.push(start + (bucketSize + 1) / 2);
        binned.y.push(max);
        binned.operationRanges.push([start + 1, end]);
    }

    return binned;
}
