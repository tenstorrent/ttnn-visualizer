// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { OpPerfLink } from '../model/DeviceOperationMapping';

export const clampToRange = (value: number, min: number, max: number) => Math.min(Math.max(value, min), max);

/**
 * @description The op<->perf mapping is resolved against the link-pinned report
 * while the performance slider spans the rows the performance tab is currently
 * displaying, so a mapped perf id can fall outside a narrowed view (a signpost
 * window, most obviously). Keep the handles inside their own track (#1812).
 *
 * A selection that misses the track entirely widens to the whole track rather
 * than clamping, because clamping would pin both handles to the same edge and
 * that reads as a legitimate one-row selection. `Performance.tsx` derives the
 * table's range through this same helper, so the widen branch is also its
 * fall back to the full report — one definition of "misses the track" for both,
 * rather than two that have to be kept in step by hand.
 */
export const clampSelectionToRange = (
    min: number,
    max: number,
    rangeMin: number,
    rangeMax: number,
): [number, number] => {
    const missesRange = max < rangeMin || min > rangeMax;

    return missesRange
        ? [rangeMin, rangeMax]
        : [clampToRange(min, rangeMin, rangeMax), clampToRange(max, rangeMin, rangeMax)];
};

/** Ids sorted ascending, each with the first mapping entry for that id and where it sits in the mapping. */
interface NearestIdIndex {
    ids: number[];
    links: OpPerfLink[];
    positions: number[];
}

export interface OpPerfLinkIndex {
    byOpId: NearestIdIndex;
    byPerfId: NearestIdIndex;
    first: OpPerfLink;
    last: OpPerfLink;
}

const buildNearestIdIndex = (links: OpPerfLink[], getId: (link: OpPerfLink) => number): NearestIdIndex => {
    const firstPositionById = new Map<number, number>();

    links.forEach((link, position) => {
        const id = getId(link);

        if (!Number.isNaN(id) && !firstPositionById.has(id)) {
            firstPositionById.set(id, position);
        }
    });

    const ids = [...firstPositionById.keys()].sort((a, b) => a - b);
    const positions = ids.map((id) => firstPositionById.get(id)!);

    return { ids, links: positions.map((position) => links[position]), positions };
};

/**
 * @description The entry whose id is nearest `id`, by binary search. An exact match is nearest.
 * On a tie between the ids either side, the one met first in the mapping wins, as a linear scan
 * over the mapping keeping the first strictly nearer entry would choose.
 */
const findNearest = ({ ids, links, positions }: NearestIdIndex, id: number): OpPerfLink | null => {
    if (ids.length === 0) {
        return null;
    }

    let low = 0;
    let high = ids.length;

    // The first id not below `id`
    while (low < high) {
        const middle = Math.floor((low + high) / 2);

        if (ids[middle] < id) {
            low = middle + 1;
        } else {
            high = middle;
        }
    }

    const below = low - 1;
    const above = low;

    if (above >= ids.length) {
        return links[below];
    }

    if (below < 0) {
        return links[above];
    }

    const distanceBelow = id - ids[below];
    const distanceAbove = ids[above] - id;

    if (distanceBelow !== distanceAbove) {
        return distanceBelow < distanceAbove ? links[below] : links[above];
    }

    return positions[below] < positions[above] ? links[below] : links[above];
};

/**
 * @description Indexes the op<->perf mapping for `mapOperationRangeToPerf` and
 * `mapPerfRangeToOperation`, which run on every linked drag step. Returns null for an empty
 * mapping. The first entry per id wins. Entries with no perf row stay in the op index, so an op
 * without one resolves to its own entry and keeps the linked handle where it is; they are left
 * out of the perf index, where they have no id to match.
 *
 * `getOpIdByPerfId` in `enrichPerfRowData.ts` maps the same data with the opposite tie rule
 * (last wins, string keys). Unifying them would move a handle or a table's linked op.
 */
export const indexOpPerfLinks = (links: OpPerfLink[]): OpPerfLinkIndex | null =>
    links.length === 0
        ? null
        : {
              byOpId: buildNearestIdIndex(links, (link) => link.opId),
              byPerfId: buildNearestIdIndex(links, (link) => Number(link.perfId)),
              first: links[0],
              last: links[links.length - 1],
          };

/**
 * @description The performance selection linked to an operation selection. Each handle maps to
 * the perf id of the nearest mapped op. A handle that maps to no perf id goes to the track's end
 * when it is past that end of the mapping, and otherwise stays where `currentSelection` has it.
 * The result is kept inside the perf track by `clampSelectionToRange`.
 */
export const mapOperationRangeToPerf = (
    [opMin, opMax]: [number, number],
    index: OpPerfLinkIndex,
    [rangeMin, rangeMax]: [number, number],
    [currentMin, currentMax]: [number, number],
): [number, number] => {
    const mappedMin = Number(findNearest(index.byOpId, opMin)?.perfId);
    const mappedMax = Number(findNearest(index.byOpId, opMax)?.perfId);
    const min = mappedMin || (opMin < index.first.opId ? rangeMin : currentMin);
    const max = mappedMax || (opMax > index.last.opId ? rangeMax : currentMax);

    return clampSelectionToRange(min, max, rangeMin, rangeMax);
};

/**
 * @description The operation selection linked to a performance selection. Each handle maps to
 * the op of the nearest perf id, with the same fallbacks as `mapOperationRangeToPerf`.
 *
 * No `clampSelectionToRange` in this direction. Op to perf maps into the perf track, whose bounds
 * come from the *view* report while the ids come from the link-pinned one, so a mapped id can land
 * outside a narrowed view. Here both sides come from the operations list (every `opId` in the
 * mapping is one of its ids, and the fallbacks are the track's own ends), so the result is inside
 * the track by construction.
 */
export const mapPerfRangeToOperation = (
    [perfMin, perfMax]: [number, number],
    index: OpPerfLinkIndex,
    [rangeMin, rangeMax]: [number, number],
    [currentMin, currentMax]: [number, number],
): [number, number] => {
    const mappedMin = findNearest(index.byPerfId, perfMin)?.opId;
    const mappedMax = findNearest(index.byPerfId, perfMax)?.opId;
    // Unlike a perf id, an op id can be 0, as in a device-op-level graph capture
    const min = mappedMin ?? (perfMin < Number(index.first.perfId ?? 0) ? rangeMin : currentMin);
    const max = mappedMax ?? (perfMax > Number(index.last.perfId ?? 0) ? rangeMax : currentMax);

    return [min, max];
};
