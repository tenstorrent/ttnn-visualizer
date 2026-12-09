// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { OperationRecord, Tensor } from '../model/APIData';
import { isDeallocate } from '../definitions/Deallocate';

function getDeallocationOperation<Operation extends Pick<OperationRecord, 'name' | 'inputs'>>(
    tensor: Tensor,
    operations: readonly Operation[],
): Operation | undefined {
    return operations.find(
        (operation) => isDeallocate(operation.name) && operation.inputs.find((input) => input.id === tensor.id),
    );
}

export default getDeallocationOperation;
