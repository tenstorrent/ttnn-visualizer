// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import {
    L1PeakContributor,
    L1PeakOperationTotals,
    L1PeakResidentPayload,
    L1PeakResponse,
    L1PeakResponsePayload,
    L1PeakTotalsPayload,
} from '../model/L1PeakDecomposition';

// The route serves the agent's port, whose answer is snake_case. These restate it as the app's
// model, as `failureResponses.ts` does for the other #2460 routes.

/**
 * JSON has no NaN or Infinity, so the server sends either as null. Both read back as NaN: the
 * tab treats any non-finite figure alike, as the client replay's NaN was. An infinite figure,
 * which only a size past the largest double gives, so now prints as NaN where the client
 * replay printed it as infinite. #2460
 */
const getFigure = (value: number | null): number => value ?? NaN;

const toTotals = (entry: L1PeakTotalsPayload): L1PeakOperationTotals => ({
    operationId: entry.operation_id,
    totalBytes: getFigure(entry.total_bytes),
    circularBufferBytes: getFigure(entry.circular_buffer_bytes),
    intermediateTensorBytes: getFigure(entry.intermediate_tensor_bytes),
    persistentTensorBytes: getFigure(entry.persistent_tensor_bytes),
    staleTensorBytes: getFigure(entry.stale_tensor_bytes),
    precision: entry.precision,
    reconciledAwayCount: entry.reconciled_away_count,
});

const toContributor = (resident: L1PeakResidentPayload): L1PeakContributor => ({
    address: getFigure(resident.address),
    bytes: getFigure(resident.bytes),
    kind: resident.kind,
    lastUsedByOperationId: resident.last_used_by_operation_id,
});

/** `GET /api/l1-peak`'s body as the app's model, each null figure read back as NaN. #2460 */
export const toL1PeakResponse = (payload: L1PeakResponsePayload): L1PeakResponse => ({
    operations: payload.operations.map(toTotals),
    top: payload.top.map((row) => ({
        ...toTotals(row),
        name: row.operation_name,
        alsoAt: row.also_at,
        largestContributor: row.largest_contributor && toContributor(row.largest_contributor),
    })),
    peak: payload.peak && toTotals(payload.peak),
    capacityBytes: payload.capacity_bytes,
    exceedsCapacity: payload.exceeds_capacity,
    reconciledAwayCount: payload.reconciled_away_count,
    unattributableStaleAddressCount: payload.unattributable_stale_address_count,
    deviceCount: payload.device_count,
});
