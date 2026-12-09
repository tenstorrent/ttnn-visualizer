// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { OperationRecord, Tensor } from '../model/APIData';

function getNextAllocationOperation<Operation extends Pick<OperationRecord, 'id' | 'outputs'>>(
    tensor: Tensor,
    operations: readonly Operation[],
): Operation | undefined {
    const startingId = tensor.consumers[tensor.consumers.length - 1];
    const matchingOperations = operations.filter(
        (operation) =>
            operation.id > startingId && operation.outputs.some((output) => output.address === tensor.address),
    );

    return matchingOperations?.[0];
}

export default getNextAllocationOperation;
