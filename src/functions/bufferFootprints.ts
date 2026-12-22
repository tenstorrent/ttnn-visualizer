// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { BufferAllocateNode, BufferData, BufferDeallocateNode, Node, NodeType } from '../model/APIData';
import { BufferType, StringBufferType, isL1BufferType } from '../model/BufferType';
import { BufferFootprint } from '../model/MemoryAllocations';
import { L1_ALIGNMENT_BYTES, L1_DEFAULT_BANK_COUNT } from '../definitions/L1MemorySize';
import { normaliseDeviceId } from './cbDeviceSlots';
import { getGraphNodeAddress } from './graphNodeParams';

type BufferEventNode = BufferAllocateNode | BufferDeallocateNode;

interface LiveAllocation {
    node: BufferEventNode;
    footprint: BufferFootprint;
    recorded: number | null;
}

// tt-metal writes an L1 Small buffer's `type` as 'L1' too.
export const isL1BufferEventNode = (node: Node): node is BufferEventNode =>
    (node.node_type === NodeType.buffer_allocate || node.node_type === NodeType.buffer_deallocate) &&
    node.params?.type === StringBufferType.L1;

/** A report's `l1_num_banks` as a bank count: anything but a positive integer is no figure. */
export const normaliseL1BankCount = (value: unknown): number | null =>
    typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : null;

// With no core count recorded, an interleaved buffer spreads over the device's L1 banks, else L1_DEFAULT_BANK_COUNT.
const getEvenSplit = (
    { size, num_cores: numCores, type }: BufferEventNode['params'],
    l1BankCount: number | null,
): BufferFootprint => {
    // useGetL1BankCount already normalises the page's count; doing it again here guards a direct caller.
    const bankCount = normaliseL1BankCount(l1BankCount) ?? L1_DEFAULT_BANK_COUNT;
    const cores = parseInt(numCores, 10) || (type === StringBufferType.L1 ? bankCount : 1);

    return { perCoreSize: parseInt(size, 10) / cores, numCores: cores };
};

const toFootprint = (
    params: BufferEventNode['params'],
    recorded: number | null,
    l1BankCount: number | null,
): BufferFootprint => {
    const evenSplit = getEvenSplit(params, l1BankCount);

    return recorded !== null ? { ...evenSplit, perCoreSize: recorded } : evenSplit;
};

const getDeviceAddressKey = (deviceId: number | undefined, address: number): string => `${deviceId ?? ''}:${address}`;

// Duplicates collapse to the largest, as `summariseOperationBuffers` and L1 pressure's `dedupeAndClipBuffers` do.
const setLargest = <K>(map: Map<K, number>, key: K, size: number): void => {
    map.set(key, Math.max(size, map.get(key) ?? 0));
};

// A report can write 0, or nothing, where it has no figure, as the L1 Memory plot reads it. Peak composition's
// `perBankBytes` keeps a 0, and its parity golden pins that.
const getRecordedSize = (value: unknown): number | null => {
    const size = Number(value);

    return Number.isFinite(size) && size > 0 ? size : null;
};

/** The post-op snapshot's L1 size at each device and address, duplicates collapsed by `setLargest`. */
const getSnapshotSizeByKey = (snapshot: readonly BufferData[]): Map<string, number> => {
    const snapshotSizeByKey = new Map<string, number>();

    snapshot.forEach((buffer) => {
        const size = getRecordedSize(buffer.max_size_per_bank);

        if (isL1BufferType(buffer.buffer_type) && size !== null) {
            setLargest(
                snapshotSizeByKey,
                getDeviceAddressKey(normaliseDeviceId(buffer.device_id), buffer.address),
                size,
            );
        }
    });

    return snapshotSizeByKey;
};

interface PairedL1BufferEvents {
    footprintByNodeId: Map<number, BufferFootprint>;
    /** The allocations the operation leaves live, by `getDeviceAddressKey`. */
    liveAllocationByKey: Map<string, LiveAllocation>;
}

const pairL1BufferEvents = (
    graph: readonly Node[],
    snapshot: readonly BufferData[],
    l1BankCount: number | null,
): PairedL1BufferEvents => {
    const snapshotDeviceIds = new Set(snapshot.map((buffer) => normaliseDeviceId(buffer.device_id)));
    // Older captures can leave `device_id` off a node, which on one device can only mean that one.
    const soleDeviceId = snapshotDeviceIds.size === 1 ? [...snapshotDeviceIds][0] : undefined;
    const liveAllocationByKey = new Map<string, LiveAllocation>();
    const footprintByNodeId = new Map<number, BufferFootprint>();

    graph.forEach((node) => {
        if (!isL1BufferEventNode(node)) {
            return;
        }

        const address = getGraphNodeAddress(node.params);
        // Pairing needs an address: a free without one can't say what it frees, so its allocation stays live.
        const key =
            address === null
                ? null
                : getDeviceAddressKey(normaliseDeviceId(node.params.device_id) ?? soleDeviceId, address);
        const recorded = getRecordedSize(node.params.max_size_per_bank);
        let footprint = toFootprint(node.params, recorded, l1BankCount);

        if (node.node_type === NodeType.buffer_allocate) {
            if (key !== null) {
                liveAllocationByKey.set(key, { node, footprint, recorded });
            }
        } else if (key !== null) {
            // A free takes its allocation's footprint, so the running totals balance.
            footprint = liveAllocationByKey.get(key)?.footprint ?? footprint;
            liveAllocationByKey.delete(key);
        }

        footprintByNodeId.set(node.id, footprint);
    });

    return { footprintByNodeId, liveAllocationByKey };
};

/**
 * The per-core size an L1 Small buffer reserves: what its node records, else its snapshot size, rounded up to the L1
 * alignment. The snapshot records the size unaligned, a buffer an earlier operation allocated has no node here, and
 * older captures record the node's size unaligned too.
 */
export const getL1SmallPerCoreSize = (snapshotSize: number, recordedSize: number | null): number =>
    Math.ceil((recordedSize ?? snapshotSize) / L1_ALIGNMENT_BYTES) * L1_ALIGNMENT_BYTES;

export interface L1BufferSizes {
    /**
     * Each L1 buffer node's footprint, by node id. Padded pages and uneven shards or banks put more than the even
     * split on a core, so a node takes its own `max_size_per_bank`, else the post-op snapshot's when the operation
     * leaves it live.
     */
    footprintByNodeId: Map<number, BufferFootprint>;
    /**
     * The per-core size each L1 Small buffer in the snapshot reserves (#2774), by address. Each device's row is
     * resolved by `getL1SmallPerCoreSize` against its own live node before devices collapse to the largest, as
     * `summariseOperationBuffers` collapses the snapshot, so one device's node can't stand in for another's row.
     */
    l1SmallSizeByAddress: Map<number, number>;
}

/** Resolves both from one pairing of the graph's allocations and frees, so the two can't pair them differently. */
export const getL1BufferSizes = (
    graph: readonly Node[],
    snapshot: readonly BufferData[],
    l1BankCount: number | null,
): L1BufferSizes => {
    const { footprintByNodeId, liveAllocationByKey } = pairL1BufferEvents(graph, snapshot, l1BankCount);
    const snapshotSizeByKey = getSnapshotSizeByKey(snapshot);

    liveAllocationByKey.forEach(({ node, recorded }, key) => {
        const size = snapshotSizeByKey.get(key);

        if (size !== undefined && recorded === null) {
            footprintByNodeId.set(node.id, toFootprint(node.params, size, l1BankCount));
        }
    });

    const l1SmallSizeByAddress = new Map<number, number>();

    snapshot.forEach((buffer) => {
        if (buffer.buffer_type === BufferType.L1_SMALL) {
            const key = getDeviceAddressKey(normaliseDeviceId(buffer.device_id), buffer.address);
            const recorded = liveAllocationByKey.get(key)?.recorded ?? null;

            setLargest(l1SmallSizeByAddress, buffer.address, getL1SmallPerCoreSize(buffer.max_size_per_bank, recorded));
        }
    });

    return { footprintByNodeId, l1SmallSizeByAddress };
};

/** `getL1BufferSizes`' footprints, for callers that need only those. */
export const getL1BufferFootprints = (
    graph: readonly Node[],
    snapshot: readonly BufferData[],
    l1BankCount: number | null,
): Map<number, BufferFootprint> => getL1BufferSizes(graph, snapshot, l1BankCount).footprintByNodeId;

/**
 * A buffer node's footprint as `getL1BufferFootprints` resolved it. A node the map lacks takes the even split over its
 * `num_cores`, else over 1, or over L1_DEFAULT_BANK_COUNT for an L1 node, since no bank count reaches this fallback.
 */
export const getBufferFootprint = (
    node: BufferEventNode,
    footprintByNodeId: ReadonlyMap<number, BufferFootprint>,
): BufferFootprint => footprintByNodeId.get(node.id) ?? getEvenSplit(node.params, null);
