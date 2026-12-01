// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { Query, QueryFilters } from '@tanstack/react-query';
import { OPERATIONS_QUERY_KEY, PERFORMANCE_REPORT_QUERY_KEY } from '../../src/definitions/ReportQueryKeys';

export type DroppedSide = 'memory' | 'performance';

// One query of each side, to run a drop's predicate against.
const PROBES: [DroppedSide, Pick<Query, 'queryKey'>][] = [
    ['memory', { queryKey: [OPERATIONS_QUERY_KEY, '/memory'] }],
    ['performance', { queryKey: [PERFORMANCE_REPORT_QUERY_KEY, 'instance'] }],
];

/**
 * The sides a `removeQueries` call's filters take, judged by its predicate on one query of
 * each. Lets a component spec say which report a pick dropped without seeding a cache;
 * `dropReportCaches.spec.ts` covers the predicate itself.
 */
export const getDroppedSides = (filters: QueryFilters | undefined): DroppedSide[] => {
    const predicate = filters?.predicate as ((query: Query) => boolean) | undefined;

    return PROBES.filter(([, query]) => predicate?.(query as Query)).map(([side]) => side);
};
