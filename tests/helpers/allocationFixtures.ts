// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { AllocationKind } from '../../src/definitions/AllocationSizes';
import { Allocation } from '../../src/model/AllocationSizes';

/** A 2 KiB L1 buffer that lives for one operation and holds no tensor. */
export const makeAllocation = (overrides: Partial<Allocation> = {}): Allocation => ({
    kind: AllocationKind.L1,
    address: 1000,
    size: 2048,
    firstOperationId: 1,
    lastOperationId: 1,
    tensorId: null,
    ...overrides,
});
