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
    /** Id and name together, as the node shows them: id first, which is where `isIdNeeded` puts its stand-ins. */
    label: string;
}

export interface OpGraphFilterEntry {
    nodeId: string;
    operationId: number;
    /** `null` for an operation. Tested as a name: its digits number repeats, layers or loads, not operations. */
    blockLabel: string | null;
    /** The node's own operation, or every one a folded block stands for. */
    operations: OperationFilterText[];
}

const LETTERS = 'abcdefghijklmnopqrstuvwxyz';
const DIGITS = '0123456789';

/**
 * A letter and a digit to try in an id's place. The query mentions neither, alone or in a range such
 * as `[x-z]`, so neither can match or be ruled out on its own account. There are none when the query
 * never asks for a digit, because it is then about names.
 */
const standInsFor = (query: string): string[] => {
    // `{3}` asks for a length, not for a digit.
    const pattern = query.replace(/\{[\d,]+\}/g, '');
    if (!/\d|\\d/.test(pattern)) {
        return [];
    }
    // `[a-z]` and `[0-9]` take any letter or digit, so they mention none.
    const mentions = pattern.toLowerCase().replace(/a-z|0-9/g, '');
    const ranges = [...mentions.matchAll(/(\w)-(\w)/g)];
    const isMentioned = (character: string) =>
        mentions.includes(character) || ranges.some(([, from, to]) => from <= character && character <= to);

    return [LETTERS, DIGITS].flatMap(
        (characters) => [...characters].find((character) => !isMentioned(character)) ?? [],
    );
};

/**
 * Whether the pattern needs the id that starts `text`: it wants digits there, so a letter won't do,
 * or those digits, so another won't. Any id at all satisfies `^(?!ttnn\.conv2d)`, so without this it
 * would match the very operations it is meant to leave out.
 */
const isIdNeeded = (matcher: GraphFilterMatcher, standIns: string[], text: string, idLength: number): boolean =>
    matcher.test(text) &&
    standIns.some((character) => !matcher.test(character.repeat(idLength) + text.slice(idLength)));

/**
 * An id on its own has no name for the pattern to leave out, so `^15\d(?!.*add)` would find the adds
 * too. It counts only if the pattern takes it with this name, or stops at the id as `^159$` does. To
 * tell, another name is tried there, a letter long: a longer one could be left out along with this
 * one, as `^15\d(?!.*[a-z]{5})` leaves out every long word.
 */
const isFoundById = (matcher: GraphFilterMatcher, standIns: string[], { id, label }: OperationFilterText): boolean =>
    isIdNeeded(matcher, standIns, label, id.length) ||
    (isIdNeeded(matcher, standIns, id, id.length) && (matcher.test(label) || !matcher.test(`${id} ${standIns[0]}`)));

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
 * still a name. A pattern that asks for no digit is about names alone, so `^\S+ ttnn\.add$` finds
 * nothing. A folded block is found by its label or by any operation inside it.
 *
 * Known limits:
 * - `^(?!159$)` leaves out an id but no name, so operation 159 is found by its name.
 * - `^159$|^(?!ttnn\.linear)` takes any id in its second half, so it never needs the one in its
 *   first, and a linear 159 is not found.
 * - `^(?![a-z].*2d)` refuses a letter in the id's place, so it looks as if it needs the id, and it
 *   finds `59 ttnn.conv2d` although it leaves that name out.
 * - `^.{3}$|^7$` takes `7 a` for its length, so it looks as if it goes on from the id to a name, and
 *   operation 7 is not found.
 */
export const findOpGraphMatches = (
    filterIndex: readonly OpGraphFilterEntry[],
    matcher: GraphFilterMatcher,
    query: string,
): OpGraphMatches => {
    const standIns = standInsFor(query);
    const ids = new Set<string>();
    const operationIdsInOrder: number[] = [];
    const buriedCountById = new Map<string, number>();
    let hiddenMatchCount = 0;

    for (const { nodeId, operationId, blockLabel, operations } of filterIndex) {
        const isLabelMatch = blockLabel !== null && matcher.test(blockLabel);
        let matchCount = 0;
        for (const operation of operations) {
            // A label that matched already speaks for its members' names, but never for their ids.
            if ((!isLabelMatch && matcher.test(operation.name)) || isFoundById(matcher, standIns, operation)) {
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
