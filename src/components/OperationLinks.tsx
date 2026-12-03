// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Link } from 'react-router';
import ROUTES from '../definitions/Routes';
import { formatOperationLabel } from '../functions/formatting';
import { OperationLabelSource } from '../functions/stackTraceSource';
import { Tensor } from '../model/APIData';

export const getOperationLink = (operationId: number, operations: readonly OperationLabelSource[]) => {
    const operation = operations.find((entry) => entry.id === operationId);

    if (!operation) {
        return null;
    }

    return (
        <Link to={`${ROUTES.OPERATIONS}/${operation.id}`}>
            {formatOperationLabel(`${operation.id} ${operation.name}`, operation.operationFileIdentifier)}
        </Link>
    );
};

/**
 * The trailing consumer of a tensor is often a `deallocate` op, which is not
 * a useful target for the user. When that's the case, prefer the consumer one
 * step earlier in the list so the link points at meaningful work.
 */
export const getLastConsumerLink = (tensor: Tensor, operations: readonly OperationLabelSource[]) => {
    const lastOperationId = tensor.consumers[tensor.consumers.length - 1];
    let operation = operations.find((entry) => entry.id === lastOperationId);

    if (operation?.name.includes('deallocate') && tensor.consumers.length > 1) {
        operation = operations.find((entry) => entry.id === tensor.consumers[tensor.consumers.length - 2]);
    }

    return operation ? getOperationLink(operation.id, operations) : null;
};
