// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * Op<->perf ids are resolved against the link-pinned report while the slider
 * spans the rows the performance tab is displaying, so a mapped id can land
 * outside the track (#1812). The `clampSelectionToRange` cases pin both halves
 * of the response: clamp when the selection still overlaps, widen when it misses
 * entirely.
 *
 * The mapping cases pin how the footer sliders carry a selection from one track
 * to the linked one (#2332): nearest match by id, the first entry per id and in
 * mapping order winning ties, and the fallbacks past the mapping's ends.
 */

import { describe, expect, it } from 'vitest';
import {
    clampSelectionToRange,
    indexOpPerfLinks,
    mapOperationRangeToPerf,
    mapPerfRangeToOperation,
} from '../src/functions/perfRangeSelection';
import { OpPerfLink } from '../src/model/DeviceOperationMapping';

const RANGE_MIN = 100;
const RANGE_MAX = 200;

describe('clampSelectionToRange', () => {
    it('leaves a selection already inside the track untouched', () => {
        expect(clampSelectionToRange(120, 180, RANGE_MIN, RANGE_MAX)).toEqual([120, 180]);
    });

    it('clamps a selection that overhangs the low edge', () => {
        expect(clampSelectionToRange(40, 180, RANGE_MIN, RANGE_MAX)).toEqual([RANGE_MIN, 180]);
    });

    it('clamps a selection that overhangs the high edge', () => {
        expect(clampSelectionToRange(120, 900, RANGE_MIN, RANGE_MAX)).toEqual([120, RANGE_MAX]);
    });

    it('clamps a selection that overhangs both edges', () => {
        expect(clampSelectionToRange(40, 900, RANGE_MIN, RANGE_MAX)).toEqual([RANGE_MIN, RANGE_MAX]);
    });

    // Clamping here would give [100, 100], which `Performance.tsx` renders as a
    // single row rather than falling back to the whole report.
    it('widens to the whole track when the selection sits entirely below it', () => {
        expect(clampSelectionToRange(5, 9, RANGE_MIN, RANGE_MAX)).toEqual([RANGE_MIN, RANGE_MAX]);
    });

    it('widens to the whole track when the selection sits entirely above it', () => {
        expect(clampSelectionToRange(500, 900, RANGE_MIN, RANGE_MAX)).toEqual([RANGE_MIN, RANGE_MAX]);
    });

    it('treats a selection touching an edge as overlapping, not missing', () => {
        expect(clampSelectionToRange(5, RANGE_MIN, RANGE_MIN, RANGE_MAX)).toEqual([RANGE_MIN, RANGE_MIN]);
        expect(clampSelectionToRange(RANGE_MAX, 900, RANGE_MIN, RANGE_MAX)).toEqual([RANGE_MAX, RANGE_MAX]);
    });

    it('holds a single-value track still', () => {
        expect(clampSelectionToRange(5, 900, RANGE_MIN, RANGE_MIN)).toEqual([RANGE_MIN, RANGE_MIN]);
    });
});

// Ops 10 to 19 map to perf ids 1 to 10 unless a case says otherwise
const link = (opId: number, perfId?: number): OpPerfLink => ({
    opId,
    perfId: perfId === undefined ? undefined : String(perfId),
});
const linkAll = (opIds: number[]) => opIds.map((opId) => link(opId, opId - 9));
const buildIndex = (links: OpPerfLink[]) => {
    const index = indexOpPerfLinks(links);

    if (!index) {
        throw new Error('Expected a non-empty mapping');
    }

    return index;
};

const OP_TRACK: [number, number] = [10, 19];
const PERF_TRACK: [number, number] = [1, 10];

describe('indexOpPerfLinks', () => {
    it('returns null for an empty mapping', () => {
        expect(indexOpPerfLinks([])).toBeNull();
    });
});

describe('mapOperationRangeToPerf', () => {
    const fullIndex = buildIndex(linkAll([10, 11, 12, 13, 14, 15, 16, 17, 18, 19]));

    it('maps each handle to its op’s perf id', () => {
        expect(mapOperationRangeToPerf([11, 18], fullIndex, PERF_TRACK, PERF_TRACK)).toEqual([2, 9]);
    });

    it('snaps an op missing from the mapping to the nearest mapped op', () => {
        const index = buildIndex(linkAll([10, 13, 14, 19]));

        expect(mapOperationRangeToPerf([12, 17], index, PERF_TRACK, PERF_TRACK)).toEqual([4, 10]);
    });

    it('breaks a tie between the ops either side in favour of the one first in the mapping', () => {
        const lowerFirst = buildIndex([link(10, 1), link(14, 5), link(19, 10)]);
        const upperFirst = buildIndex([link(14, 5), link(10, 1), link(19, 10)]);

        expect(mapOperationRangeToPerf([12, 19], lowerFirst, PERF_TRACK, PERF_TRACK)).toEqual([1, 10]);
        expect(mapOperationRangeToPerf([12, 19], upperFirst, PERF_TRACK, PERF_TRACK)).toEqual([5, 10]);
    });

    it('uses the first perf id when an op appears more than once', () => {
        const index = buildIndex([link(10, 3), link(10, 5), ...linkAll([11, 19])]);

        expect(mapOperationRangeToPerf([10, 19], index, PERF_TRACK, PERF_TRACK)).toEqual([3, 10]);
    });

    it('keeps the current handle for an op with no perf row', () => {
        const index = buildIndex([link(10, 1), link(12), link(13, 4), link(15), link(19, 10)]);

        expect(mapOperationRangeToPerf([12, 15], index, PERF_TRACK, [2, 8])).toEqual([2, 8]);
    });

    it('falls back to the track’s ends past the mapping’s ends', () => {
        const index = buildIndex([link(12), link(13, 4), link(17, 8), link(18)]);

        expect(mapOperationRangeToPerf([10, 19], index, PERF_TRACK, [3, 7])).toEqual(PERF_TRACK);
    });

    it('maps the mapping’s first and last ops exactly', () => {
        expect(mapOperationRangeToPerf([10, 19], fullIndex, PERF_TRACK, [3, 7])).toEqual(PERF_TRACK);
    });

    it('maps every op to the only entry of a one-entry mapping', () => {
        const index = buildIndex([link(14, 5)]);

        expect(mapOperationRangeToPerf([10, 19], index, PERF_TRACK, [3, 7])).toEqual([5, 5]);
    });

    it('keeps the current handles when no op has a perf row', () => {
        const index = buildIndex([link(10), link(14), link(19)]);

        expect(mapOperationRangeToPerf([12, 16], index, PERF_TRACK, [3, 7])).toEqual([3, 7]);
    });

    // A device-op-level graph capture numbers its ops from 0
    it('maps op 0 at either handle to its perf id', () => {
        const index = buildIndex([link(0, 2), link(5, 4)]);

        expect(mapOperationRangeToPerf([0, 5], index, PERF_TRACK, [3, 9])).toEqual([2, 4]);
        expect(mapOperationRangeToPerf([0, 0], index, PERF_TRACK, [3, 9])).toEqual([2, 2]);
    });

    it('clamps a mapped id that lands outside a narrowed perf track', () => {
        expect(mapOperationRangeToPerf([11, 18], fullIndex, [4, 6], [4, 6])).toEqual([4, 6]);
    });
});

describe('mapPerfRangeToOperation', () => {
    const fullIndex = buildIndex(linkAll([10, 11, 12, 13, 14, 15, 16, 17, 18, 19]));

    it('maps each handle to its perf id’s op', () => {
        expect(mapPerfRangeToOperation([2, 9], fullIndex, OP_TRACK, OP_TRACK)).toEqual([11, 18]);
    });

    it('snaps a perf id missing from the mapping to the nearest mapped one', () => {
        const index = buildIndex(linkAll([10, 13, 14, 19]));

        expect(mapPerfRangeToOperation([3, 8], index, OP_TRACK, OP_TRACK)).toEqual([13, 19]);
    });

    it('breaks a tie between the perf ids either side in favour of the one first in the mapping', () => {
        const lowerFirst = buildIndex([link(10, 1), link(14, 5), link(19, 10)]);
        const upperFirst = buildIndex([link(14, 5), link(10, 1), link(19, 10)]);

        expect(mapPerfRangeToOperation([3, 10], lowerFirst, OP_TRACK, OP_TRACK)).toEqual([10, 19]);
        expect(mapPerfRangeToOperation([3, 10], upperFirst, OP_TRACK, OP_TRACK)).toEqual([14, 19]);
    });

    it('maps every perf id to the only entry of a one-entry mapping', () => {
        const index = buildIndex([link(14, 5)]);

        expect(mapPerfRangeToOperation([1, 10], index, OP_TRACK, [12, 16])).toEqual([14, 14]);
    });

    it('uses the first op when a perf id appears more than once', () => {
        const index = buildIndex([link(10, 1), link(11, 2), link(12, 2), link(19, 10)]);

        expect(mapPerfRangeToOperation([2, 10], index, OP_TRACK, OP_TRACK)).toEqual([11, 19]);
    });

    // Without a perf id such an entry cannot be nearest any perf id, wherever it sits in the mapping
    it('ignores ops with no perf row', () => {
        const index = buildIndex([link(10), link(11, 2), link(15), link(19, 10)]);

        expect(mapPerfRangeToOperation([1, 9], index, OP_TRACK, OP_TRACK)).toEqual([11, 19]);
    });

    it('does not clamp to the op track', () => {
        expect(mapPerfRangeToOperation([2, 9], fullIndex, [12, 16], [12, 16])).toEqual([11, 18]);
    });

    // A device-op-level graph capture numbers its ops from 0
    it('maps either handle to op 0', () => {
        const index = buildIndex([link(0, 2), link(5, 4)]);

        expect(mapPerfRangeToOperation([2, 4], index, [0, 17], [5, 9])).toEqual([0, 5]);
        expect(mapPerfRangeToOperation([2, 2], index, [0, 17], [5, 9])).toEqual([0, 0]);
    });

    // The mapping's end entries have no perf id, which the end checks read as 0
    it('keeps the current min and takes the track’s max when no op has a perf id', () => {
        const index = buildIndex([link(10), link(19)]);

        expect(mapPerfRangeToOperation([3, 7], index, OP_TRACK, [12, 16])).toEqual([12, 19]);
    });
});
