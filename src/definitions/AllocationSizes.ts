// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { cssVar } from '../functions/colour';
import { BufferType, BufferTypeLabel } from '../model/BufferType';

/** What made an allocation: a buffer of one type, or a circular buffer from the captured graph. */
export enum AllocationKind {
    L1 = 'L1',
    L1_SMALL = 'L1_SMALL',
    CIRCULAR_BUFFER = 'CIRCULAR_BUFFER',
    DRAM = 'DRAM',
}

/** Stack order, bottom to top: the three L1-resident kinds sit together under DRAM. */
export const ALLOCATION_KINDS: readonly AllocationKind[] = [
    AllocationKind.L1,
    AllocationKind.L1_SMALL,
    AllocationKind.CIRCULAR_BUFFER,
    AllocationKind.DRAM,
];

export type BufferAllocationKind = Exclude<AllocationKind, AllocationKind.CIRCULAR_BUFFER>;

export const BUFFER_TYPE_BY_ALLOCATION_KIND: Readonly<Record<BufferAllocationKind, BufferType>> = {
    [AllocationKind.L1]: BufferType.L1,
    [AllocationKind.L1_SMALL]: BufferType.L1_SMALL,
    [AllocationKind.DRAM]: BufferType.DRAM,
};

export const ALLOCATION_KIND_LABEL: Readonly<Record<AllocationKind, string>> = {
    [AllocationKind.L1]: BufferTypeLabel[BufferType.L1],
    [AllocationKind.L1_SMALL]: BufferTypeLabel[BufferType.L1_SMALL],
    [AllocationKind.CIRCULAR_BUFFER]: 'Circular buffer',
    [AllocationKind.DRAM]: BufferTypeLabel[BufferType.DRAM],
};

/** A buffer's size is what one bank holds; a circular buffer's is what one core holds. */
export const SIZE_BASIS_BY_ALLOCATION_KIND: Readonly<Record<AllocationKind, string>> = {
    [AllocationKind.L1]: 'per bank',
    [AllocationKind.L1_SMALL]: 'per bank',
    [AllocationKind.CIRCULAR_BUFFER]: 'per core',
    [AllocationKind.DRAM]: 'per bank',
};

/** Resolved on use, not at import: `cssVar` reads the stylesheet, which tests such as `allocationSizes.spec.ts` never load. */
export const getAllocationKindColours = (): Readonly<Record<AllocationKind, string>> => ({
    [AllocationKind.L1]: cssVar('--buffer-type-l1'),
    [AllocationKind.L1_SMALL]: cssVar('--buffer-type-l1-small'),
    [AllocationKind.CIRCULAR_BUFFER]: cssVar('--buffer-type-cb'),
    [AllocationKind.DRAM]: cssVar('--buffer-type-dram'),
});

/** Buckets wholly below this get the small-allocation band; 1 KiB is a bucket edge, so none straddles it. */
export const SMALL_ALLOCATION_THRESHOLD_BYTES = 1024;

export const SAMPLES_PER_BUCKET_SEGMENT = 3;

/** Fade for the columns a selection leaves out, so the selected one reads as the filter's source. */
export const UNSELECTED_BUCKET_OPACITY = 0.35;

export const SMALL_ALLOCATION_BAND_OPACITY = 0.25;

export const ALLOCATION_SIZE_HISTOGRAM_HEIGHT = 340;

export const ALLOCATION_SIZE_FILTER_HINT = 'Click a column to list its allocations';
