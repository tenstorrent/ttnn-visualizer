// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { formatOperationIdLabel } from '../../functions/formatting';
import type { GraphFilterMatcher } from '../../functions/graphFilterMatcher';
import { memberOperationIdsOf } from './opGraphMemberTime';
import type { OpGraphNodeIndexEntry } from './opGraphTypes';

export interface OpGraphMatches {
    ids: Set<string>;
    operationIdsInOrder: number[];
    hiddenMatchCount: number;
    buriedCountById: Map<string, number>;
}

interface OperationFilterText {
    name: string;
    id: string;
    /** Id and name together, as the node shows them. */
    label: string;
}

export interface OpGraphFilterEntry {
    nodeId: string;
    operationId: number;
    /** `null` for an operation. Its digits count repeats, layers or loads, so they are never read as an id. */
    blockLabel: string | null;
    /** The node's own operation, or every one a folded block stands for. */
    operations: OperationFilterText[];
}

// A letter, so a pattern asking only for some character or word still finds one there.
const ID_MASK = 'x';

/**
 * Whether the id that starts `text` is what the pattern matched. Any id at all satisfies
 * `^(?!ttnn\.add)`, so without this it would match the very adds it is meant to leave out.
 */
const needsId = (matcher: GraphFilterMatcher, text: string, idLength: number): boolean =>
    matcher.test(text) && !matcher.test(ID_MASK.repeat(idLength) + text.slice(idLength));

const matchesById = (matcher: GraphFilterMatcher, { id, label }: OperationFilterText): boolean =>
    needsId(matcher, id, id.length) || needsId(matcher, label, id.length);

/** Built once per delivered graph, so a keystroke walks these texts rather than composing them. */
export const buildOpGraphFilterIndex = (nodeIndex: readonly OpGraphNodeIndexEntry[]): OpGraphFilterEntry[] =>
    nodeIndex.map((entry) => {
        const names = entry.memberNames ?? [entry.name];

        return {
            nodeId: entry.id,
            operationId: entry.operationId,
            blockLabel: entry.memberNames === undefined ? null : entry.name,
            operations: memberOperationIdsOf(entry).map((operationId, position) => ({
                name: names[position],
                id: String(operationId),
                label: formatOperationIdLabel(operationId, names[position], undefined),
            })),
        };
    });

/**
 * An operation is found by its name, by its id, or by the two together as its node shows them
 * (`159 ttnn.add`). Each is tested on its own, so `^159$` is exactly that operation and `^ttnn` is
 * still a name. A folded block is found by its label or by any operation inside it.
 */
export const findOpGraphMatches = (
    filterIndex: readonly OpGraphFilterEntry[],
    matcher: GraphFilterMatcher,
): OpGraphMatches => {
    const ids = new Set<string>();
    const operationIdsInOrder: number[] = [];
    const buriedCountById = new Map<string, number>();
    let hiddenMatchCount = 0;

    for (const { nodeId, operationId, blockLabel, operations } of filterIndex) {
        const isLabelMatch = blockLabel !== null && matcher.test(blockLabel);
        let matchCount = 0;
        for (const operation of operations) {
            // A label that matched already speaks for its members' names, but never for their ids.
            if ((!isLabelMatch && matcher.test(operation.name)) || matchesById(matcher, operation)) {
                matchCount += 1;
            }
        }
        if (isLabelMatch || matchCount > 0) {
            ids.add(nodeId);
            operationIdsInOrder.push(operationId);
        }
        if (blockLabel !== null && matchCount > 0) {
            buriedCountById.set(nodeId, matchCount);
            hiddenMatchCount += matchCount;
        }
    }

    return { ids, operationIdsInOrder, hiddenMatchCount, buriedCountById };
};
