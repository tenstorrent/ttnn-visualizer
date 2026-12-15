// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { L1PeakPrecision, L1ResidentKind } from '../src/definitions/L1PeakDecomposition';
import { toL1PeakResponse } from '../src/functions/l1PeakResponse';
import { L1PeakResponsePayload, L1PeakTotalsPayload } from '../src/model/L1PeakDecomposition';

// `GET /api/l1-peak` sends the agent tool's snake_case, and null for a non-finite figure since
// JSON has none (#2460). The tab was written against the client replay's camelCase and NaN.
const nullTotals = (operationId: number): L1PeakTotalsPayload => ({
    operation_id: operationId,
    total_bytes: null,
    circular_buffer_bytes: null,
    intermediate_tensor_bytes: null,
    persistent_tensor_bytes: null,
    stale_tensor_bytes: null,
    precision: L1PeakPrecision.EXACT,
    reconciled_away_count: 0,
});

const served: L1PeakResponsePayload = {
    operations: [nullTotals(1)],
    top: [
        {
            ...nullTotals(1),
            operation_name: null,
            also_at: [],
            largest_contributor: {
                address: null,
                bytes: null,
                kind: L1ResidentKind.PERSISTENT_TENSOR,
                last_used_by_operation_id: null,
            },
        },
    ],
    peak: nullTotals(1),
    capacity_bytes: null,
    exceeds_capacity: false,
    reconciled_away_count: 0,
    unattributable_stale_address_count: 0,
    device_count: 1,
};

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
            top: [{ ...served.top[0], largest_contributor: null }],
        });

        expect(response.peak).toBeNull();
        expect(response.capacityBytes).toBeNull();
        expect(response.top[0].name).toBeNull();
        expect(response.top[0].largestContributor).toBeNull();
    });

    it('restates every field in the app’s names', () => {
        const response = toL1PeakResponse({
            operations: [
                {
                    operation_id: 2,
                    total_bytes: 4096,
                    circular_buffer_bytes: 1024,
                    intermediate_tensor_bytes: 1024,
                    persistent_tensor_bytes: 1024,
                    stale_tensor_bytes: 1024,
                    precision: L1PeakPrecision.UPPER_BOUND,
                    reconciled_away_count: 3,
                },
            ],
            top: [
                {
                    ...nullTotals(2),
                    total_bytes: 4096,
                    operation_name: 'ttnn.add',
                    also_at: [5, 9],
                    largest_contributor: {
                        address: 1000,
                        bytes: 600,
                        kind: L1ResidentKind.STALE_TENSOR,
                        last_used_by_operation_id: 1,
                    },
                },
            ],
            peak: null,
            capacity_bytes: 1499136,
            exceeds_capacity: true,
            reconciled_away_count: 4,
            unattributable_stale_address_count: 5,
            device_count: 8,
        });

        expect(response.operations).toEqual([
            {
                operationId: 2,
                totalBytes: 4096,
                circularBufferBytes: 1024,
                intermediateTensorBytes: 1024,
                persistentTensorBytes: 1024,
                staleTensorBytes: 1024,
                precision: L1PeakPrecision.UPPER_BOUND,
                reconciledAwayCount: 3,
            },
        ]);
        expect(response.top[0]).toMatchObject({
            operationId: 2,
            totalBytes: 4096,
            name: 'ttnn.add',
            alsoAt: [5, 9],
            largestContributor: {
                address: 1000,
                bytes: 600,
                kind: L1ResidentKind.STALE_TENSOR,
                lastUsedByOperationId: 1,
            },
        });
        expect(response).toMatchObject({
            capacityBytes: 1499136,
            exceedsCapacity: true,
            reconciledAwayCount: 4,
            unattributableStaleAddressCount: 5,
            deviceCount: 8,
        });
    });
});
