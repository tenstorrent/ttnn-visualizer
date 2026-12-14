// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { L1PeakContributor, L1PeakOperationTotals, L1PeakResponse } from '../model/L1PeakDecomposition';

/** JSON has no NaN, so the server sends a non-finite figure as null; the client replay produced NaN there. */
const figure = (value: number | null): number => value ?? NaN;

const toTotals = (entry: L1PeakOperationTotals): L1PeakOperationTotals => ({
    ...entry,
    totalBytes: figure(entry.totalBytes),
    circularBufferBytes: figure(entry.circularBufferBytes),
    intermediateTensorBytes: figure(entry.intermediateTensorBytes),
    persistentTensorBytes: figure(entry.persistentTensorBytes),
    staleTensorBytes: figure(entry.staleTensorBytes),
});

const toContributor = (contributor: L1PeakContributor): L1PeakContributor => ({
    ...contributor,
    address: figure(contributor.address),
    bytes: figure(contributor.bytes),
});

/** `GET /api/l1-peak`'s answer with each null figure read back as the NaN the client replay gave. #2460 */
export const toL1PeakResponse = (response: L1PeakResponse): L1PeakResponse => ({
    ...response,
    operations: response.operations.map(toTotals),
    top: response.top.map((row) => ({
        ...row,
        ...toTotals(row),
        largestContributor: row.largestContributor && toContributor(row.largestContributor),
    })),
    peak: response.peak && toTotals(response.peak),
});
