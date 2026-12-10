// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo } from 'react';
import indexFirstById from '../functions/indexFirstById';
import { OperationLabelSource, toOperationLabelSource } from '../functions/stackTraceSource';
import { useOperationSummaries } from './useAPI';

/**
 * Each operation's link and label source, by id, from its summary: the OP column's tooltips and
 * the tensor drawer's links read the same projection, and look an id up without a scan. Ids can
 * repeat in a report; the first summary per id wins, as the drawer and the detail route pick it.
 * #2460
 */
const useOperationLabels = (): ReadonlyMap<number, OperationLabelSource> | undefined => {
    const { data: operationSummaries } = useOperationSummaries();

    return useMemo(() => {
        if (!operationSummaries) {
            return undefined;
        }

        const summaryById = indexFirstById(operationSummaries, (summary) => summary.id);

        return new Map([...summaryById].map(([id, summary]) => [id, toOperationLabelSource(summary)]));
    }, [operationSummaries]);
};

export default useOperationLabels;
