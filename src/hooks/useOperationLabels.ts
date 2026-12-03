// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo } from 'react';
import { OperationLabelSource, toOperationLabelSource } from '../functions/stackTraceSource';
import { useOperationSummaries } from './useAPI';

/**
 * Each operation's link and label source, by id, from its summary: the OP column's tooltips and
 * the tensor drawer's links read the same projection, and look an id up without a scan. #2460
 */
const useOperationLabels = (): ReadonlyMap<number, OperationLabelSource> | undefined => {
    const { data: operationSummaries } = useOperationSummaries();

    return useMemo(
        () =>
            operationSummaries &&
            new Map(operationSummaries.map((summary) => [summary.id, toOperationLabelSource(summary)])),
        [operationSummaries],
    );
};

export default useOperationLabels;
