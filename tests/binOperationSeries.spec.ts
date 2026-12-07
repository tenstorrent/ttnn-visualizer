// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { OperationBinSummary } from '../src/definitions/PerformanceCharts';
import { binOperationSeries, getBarsEnd, getOperationBucketSize } from '../src/functions/binOperationSeries';

describe('getOperationBucketSize', () => {
    it.each<[number, number, number]>([
        [0, 2000, 1],
        [2000, 2000, 1],
        [2001, 2000, 2],
        [4000, 2000, 2],
        [100000, 2000, 50],
        [100001, 2000, 51],
    ])('gives %i operations over at most %i columns %i operations per bar', (operations, columns, expected) => {
        expect(getOperationBucketSize(operations, columns)).toBe(expected);
    });

    it('never draws more bars than the budget', () => {
        const operations = 100001;
        const bucketSize = getOperationBucketSize(operations, 2000);

        expect(Math.ceil(operations / bucketSize)).toBeLessThanOrEqual(2000);
    });
});

describe('binOperationSeries', () => {
    it('keeps each value as its own bar at a bucket size of 1', () => {
        expect(binOperationSeries([3, null, 5], 1)).toEqual({
            x: [1, 2, 3],
            y: [3, null, 5],
            operationRanges: [
                [1, 1],
                [2, 2],
                [3, 3],
            ],
        });
    });

    it('takes the highest value of each bucket, so a lone slow operation survives', () => {
        expect(binOperationSeries([1, 900, 2, 3, 4, 5], 3).y).toEqual([900, 5]);
    });

    it('takes the lowest value of each bucket when asked, so a lone few-core operation survives', () => {
        expect(binOperationSeries([64, 1, 64, 64, 32, 64], 3, OperationBinSummary.LOWEST).y).toEqual([1, 32]);
    });

    it('skips missing and non-finite values for the lowest too', () => {
        expect(binOperationSeries([null, NaN, 8, -Infinity, null, null], 3, OperationBinSummary.LOWEST).y).toEqual([
            8,
            null,
        ]);
    });

    it('skips missing and non-finite values, and leaves a bucket of none empty', () => {
        expect(binOperationSeries([null, null, NaN, 7, Infinity, null], 3).y).toEqual([null, 7]);
    });

    it('names the 1-based operations each bar covers, the last one short', () => {
        expect(binOperationSeries([1, 2, 3, 4, 5, 6, 7], 3).operationRanges).toEqual([
            [1, 3],
            [4, 6],
            [7, 7],
        ]);
    });

    it('centres each bar on its bucket in operation numbers', () => {
        expect(binOperationSeries([1, 2, 3, 4, 5, 6, 7], 3).x).toEqual([2, 5, 8]);
        expect(binOperationSeries([1, 2, 3, 4], 2).x).toEqual([1.5, 3.5]);
    });

    it('puts reports of different lengths on the same grid', () => {
        const longer = binOperationSeries(
            Array.from({ length: 10 }, () => 1),
            4,
        );
        const shorter = binOperationSeries(
            Array.from({ length: 6 }, () => 1),
            4,
        );

        expect(shorter.x).toEqual(longer.x.slice(0, shorter.x.length));
    });

    it.each([0, -1])('returns no bars for a bucket size of %i', (bucketSize) => {
        expect(binOperationSeries([1, 2], bucketSize)).toEqual({ x: [], y: [], operationRanges: [] });
    });

    it('returns no bars for no operations', () => {
        expect(binOperationSeries([], 5)).toEqual({ x: [], y: [], operationRanges: [] });
    });
});

describe('getBarsEnd', () => {
    it.each<[number, number, number]>([
        [2000, 1, 2000.5],
        [2001, 2, 2002.5],
        [100000, 50, 100000.5],
        [100001, 51, 100011.5],
    ])('ends %i operations in buckets of %i at %d', (operations, bucketSize, expected) => {
        expect(getBarsEnd(operations, bucketSize)).toBe(expected);
    });

    it.each<[number, number]>([
        [2000, 1],
        [2001, 2],
        [7, 3],
        [100001, 51],
    ])('reaches past the far edge of the last bar for %i operations in buckets of %i', (operations, bucketSize) => {
        const { x } = binOperationSeries(
            Array.from({ length: operations }, () => 1),
            bucketSize,
        );

        expect(x.at(-1)! + bucketSize / 2).toBeLessThanOrEqual(getBarsEnd(operations, bucketSize));
    });
});
