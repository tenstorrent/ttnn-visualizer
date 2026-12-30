// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { buildOpGraphFilterIndex, findOpGraphMatches } from '../src/components/operation-graph/opGraphFilter';
import type { OpGraphNodeIndexEntry } from '../src/components/operation-graph/opGraphTypes';
import { GraphFilterMode } from '../src/definitions/GraphFilterMode';
import { buildGraphFilterMatcher } from '../src/functions/graphFilterMatcher';

const { SUBSTRING, REGEX } = GraphFilterMode;

const operation = (operationId: number, name: string): OpGraphNodeIndexEntry => ({
    id: String(operationId),
    operationId,
    name,
});

const block = (label: string, members: [operationId: number, name: string][]): OpGraphNodeIndexEntry => ({
    id: `block:${members[0][0]}`,
    operationId: members[0][0],
    name: label,
    memberNames: members.map(([, name]) => name),
    memberOperationIds: members.map(([operationId]) => operationId),
});

const OPERATIONS = [
    operation(12, 'ttnn.add'),
    operation(59, 'ttnn.conv2d'),
    operation(159, 'ttnn.matmul'),
    operation(1590, 'ttnn.add'),
];

const find = (mode: GraphFilterMode, query: string, nodeIndex: OpGraphNodeIndexEntry[] = OPERATIONS) =>
    findOpGraphMatches(buildOpGraphFilterIndex(nodeIndex), buildGraphFilterMatcher(mode, query), query);

const findIds = (mode: GraphFilterMode, query: string, nodeIndex?: OpGraphNodeIndexEntry[]) =>
    find(mode, query, nodeIndex).operationIdsInOrder;

describe('findOpGraphMatches', () => {
    it.each([
        ['an id', SUBSTRING, '159', [159, 1590]],
        ['a name', SUBSTRING, 'MATMUL', [159]],
        ['an id with its name', SUBSTRING, '159 ttnn', [159]],
        ['a digit in an id or a name', SUBSTRING, '2', [12, 59]],
        ['an exact id', REGEX, '^159$', [159]],
        ['an exact name', REGEX, '^ttnn\\.add$', [12, 1590]],
        ['any id with part of a name', REGEX, '^\\d+ [a-z]+\\.conv', [59]],
        ['any id with a name without digits', REGEX, '^\\d+ [a-z]+\\.[a-z]+$', [12, 159, 1590]],
        ['any id with a name from T to Z', REGEX, '^\\d+ [t-z]', [12, 59, 159, 1590]],
        ['a two-digit id, or a name from A to F', REGEX, '^\\d{2}$|^[A-C]|^[D-F]', [12, 59]],
        // The label `159 ttnn.matmul` is 15 characters long.
        ['an exact id beside any text of 5, 14 or over 15 characters', REGEX, '^(.{5}|.{14}|.{16,})$|^159$', [159]],
        ['an exact id beside five letters in a row', REGEX, '[a-z]{5}|^1590$', [159, 1590]],
        ['every id but one', REGEX, '^(?!159\\b)\\d+', [12, 59, 1590]],
        ['every name, though the pattern leaves out an id', REGEX, '^(?!159)', [12, 59, 159, 1590]],
    ])('finds %s in %s mode: %s', (_, mode, query, expected) => {
        expect(findIds(mode, query)).toEqual(expected);
    });

    // `\D+` takes every name but conv2d, so operation 59 is here only if its id was found.
    it.each(['[0-4]\\d', '\\d0', 'x[0-9]'])('finds an exact id beside names without digits and %s', (other) => {
        expect(findIds(REGEX, `^(59|\\D+|${other})$`)).toEqual([12, 59, 159, 1590]);
    });

    it.each([
        ['^(?!ttnn\\.add)', [59, 159]],
        ['^(?!ttnn\\.conv2d)', [12, 159, 1590]],
        ['^[^a-c2]+$', []],
        ['^15\\d+\\b(?!.*matmul)', [1590]],
        ['[^a-z.]', [59]],
        ['[^a-z.]{2}', []],
        ['^(?!.*2d).{3}$', []],
        ['^\\S+ ttnn\\.add$', []],
    ])('does not find an operation just because its id happens to fit %s', (query, expected) => {
        expect(findIds(REGEX, query)).toEqual(expected);
    });

    // Every character in turn, because a filter that gave one a role of its own would misread only the
    // patterns about it. The `2d` is there for its digit: without one, a pattern is about names alone.
    it.each([...'abcdefghijklmnopqrstuvwxyz0123456789'])('reads "%s" like any other character', (character) => {
        const [holder, other] = [11, 22, 33].filter((operationId) => !String(operationId).includes(character));
        const operations = [operation(holder, character), operation(other, '_')];

        expect(findIds(REGEX, `^(?!.*(${character}|2d))`, operations)).toEqual([other]);
        expect(findIds(REGEX, `^${other}$|${character}`, operations)).toEqual([holder, other]);
    });

    it.each([
        ['an empty query', ''],
        ['an unfinished pattern', '(159'],
    ])('finds nothing for %s', (_, query) => {
        expect(findIds(REGEX, query)).toEqual([]);
    });

    describe('folded blocks', () => {
        const BLOCK = block('conv2d + add + relu × 12', [
            [12, 'ttnn.conv2d'],
            [13, 'ttnn.add'],
            [14, 'ttnn.relu'],
        ]);

        it('counts the ids inside a block under that block, and one on its own node as itself', () => {
            expect(find(REGEX, '^(13|14|20)$', [BLOCK, operation(20, 'ttnn.add')])).toEqual({
                ids: new Set(['block:12', '20']),
                operationIdsInOrder: [12, 20],
                hiddenMatchCount: 2,
                buriedCountById: new Map([['block:12', 2]]),
            });
        });

        it('pairs each id inside with its own name', () => {
            expect(findIds(REGEX, '^13 ttnn\\.add$', [BLOCK])).toEqual([12]);
            expect(findIds(REGEX, '^13 ttnn\\.conv2d$', [BLOCK])).toEqual([]);
        });

        it.each([
            ['conv2d', 0],
            ['12', 1],
            ['2', 1],
        ])('counts the ids inside, but not the names, when the label matches as well: %s', (query, expected) => {
            const { ids, hiddenMatchCount } = find(SUBSTRING, query, [BLOCK]);

            expect(ids).toEqual(new Set(['block:12']));
            expect(hiddenMatchCount).toBe(expected);
        });
    });
});
