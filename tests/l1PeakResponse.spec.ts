// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { L1PeakPrecision, L1ResidentKind } from '../src/definitions/L1PeakDecomposition';
import { toL1PeakResponse } from '../src/functions/l1PeakResponse';
import { L1PeakResponse } from '../src/model/L1PeakDecomposition';

// JSON has no NaN, so `GET /api/l1-peak` sends a non-finite figure as null (#2460). The tab was
// written against the client replay's NaN, which sorts and formats differently from null.
const NULL_TOTALS = {
    totalBytes: null,
    circularBufferBytes: null,
    intermediateTensorBytes: null,
    persistentTensorBytes: null,
    staleTensorBytes: null,
};

const served = {
    operations: [{ operationId: 1, ...NULL_TOTALS, precision: L1PeakPrecision.EXACT, reconciledAwayCount: 0 }],
    top: [
        {
            operationId: 1,
            ...NULL_TOTALS,
            precision: L1PeakPrecision.EXACT,
            reconciledAwayCount: 0,
            name: null,
            alsoAt: [],
            largestContributor: {
                address: null,
                bytes: null,
                kind: L1ResidentKind.PERSISTENT_TENSOR,
                lastUsedByOperationId: null,
            },
        },
    ],
    peak: { operationId: 1, ...NULL_TOTALS, precision: L1PeakPrecision.EXACT, reconciledAwayCount: 0 },
    capacityBytes: null,
    exceedsCapacity: false,
    reconciledAwayCount: 0,
    unattributableStaleAddressCount: 0,
    deviceCount: 1,
} as unknown as L1PeakResponse;

describe('toL1PeakResponse', () => {
    it('reads every null figure back as NaN', () => {
        const response = toL1PeakResponse(served);
        const [operation] = response.operations;
        const [row] = response.top;

        [operation, row, response.peak!].forEach((entry) => {
            expect(entry.totalBytes).toBeNaN();
            expect(entry.circularBufferBytes).toBeNaN();
            expect(entry.intermediateTensorBytes).toBeNaN();
            expect(entry.persistentTensorBytes).toBeNaN();
            expect(entry.staleTensorBytes).toBeNaN();
        });
        expect(row.largestContributor!.address).toBeNaN();
        expect(row.largestContributor!.bytes).toBeNaN();
    });

    it('leaves what may be null as null', () => {
        const response = toL1PeakResponse({
            ...served,
            peak: null,
            top: [{ ...served.top[0], largestContributor: null }],
        });

        expect(response.peak).toBeNull();
        expect(response.capacityBytes).toBeNull();
        expect(response.top[0].name).toBeNull();
        expect(response.top[0].largestContributor).toBeNull();
        expect(response.operations[0].precision).toBe(L1PeakPrecision.EXACT);
    });

    it('keeps finite figures as sent', () => {
        const finite = {
            ...served,
            operations: [{ ...served.operations[0], totalBytes: 4096 }],
        } as L1PeakResponse;

        expect(toL1PeakResponse(finite).operations[0].totalBytes).toBe(4096);
    });
});
