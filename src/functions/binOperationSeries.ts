// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { OperationBinSummary } from '../definitions/PerformanceCharts';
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
 * can still group them side by side. Sized from every report's operations together, since Plotly's
 * cost is the bars on the chart, not per report; 1 means every operation keeps its own bar.
 */
export const getOperationBucketSize = (totalOperationCount: number, maxColumns: number): number =>
    totalOperationCount <= maxColumns ? 1 : Math.ceil(totalOperationCount / maxColumns);

/**
 * Where on the operation axis the last bar's span ends, so an axis reaching it shows that bar whole.
 * A short last bucket is still centred on its full span so every report keeps one grid, which puts
 * its bar past the last operation; even a bar per operation reaches half an operation past it.
 */
export const getBarsEnd = (maxOperationCount: number, bucketSize: number): number =>
    Math.ceil(maxOperationCount / bucketSize) * bucketSize + 0.5;

/**
 * Reduces an operation-indexed series to one bar per `bucketSize` consecutive operations, each the
 * highest or lowest of its finite values (see `OperationBinSummary`). A mean would hide the one
 * outlying operation a reader is scanning for.
 *
 * Buckets sit on a fixed grid from operation 1, not split proportionally like `reduceToColumns`,
 * so a comparison report of a different length still bins onto the same x positions. A bar is
 * centred on its bucket's nominal span, so the x axis stays in operation numbers and a full-
 * resolution line drawn over the bars still lines up with them.
 */
export function binOperationSeries(
    values: readonly (number | null)[],
    bucketSize: number,
    summary: OperationBinSummary = OperationBinSummary.HIGHEST,
): BinnedOperationSeries {
    const isHighest = summary === OperationBinSummary.HIGHEST;
    const binned: BinnedOperationSeries = { x: [], y: [], operationRanges: [] };

    if (bucketSize < 1) {
        return binned;
    }

    for (let start = 0; start < values.length; start += bucketSize) {
        const end = Math.min(values.length, start + bucketSize);
        let kept: number | null = null;

        for (let index = start; index < end; index++) {
            const value = values[index];

            if (isValidNumber(value) && (kept === null || (isHighest ? value > kept : value < kept))) {
                kept = value;
            }
        }

        binned.x.push(start + (bucketSize + 1) / 2);
        binned.y.push(kept);
        binned.operationRanges.push([start + 1, end]);
    }

    return binned;
}
