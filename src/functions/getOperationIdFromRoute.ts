// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

const OPERATION_ID_SEGMENT = /^\d+$/;

/**
 * @description The operation id a route's `:operationId` segment names, or null when it names none.
 * The whole segment has to be decimal digits: `parseInt` read a numeric prefix, so `5abc` opened
 * operation 5 and `1.5` operation 1, and a bare non-numeric segment became `NaN`, which a query key
 * hashes as `null` and so shares the "no operation" cache entry. #2007, #2743
 */
export default function getOperationIdFromRoute(segment: string | undefined): number | null {
    if (segment === undefined || !OPERATION_ID_SEGMENT.test(segment)) {
        return null;
    }

    const operationId = Number(segment);

    return Number.isSafeInteger(operationId) ? operationId : null;
}
