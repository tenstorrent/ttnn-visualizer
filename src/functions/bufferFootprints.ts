// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { BufferAllocateNode, BufferData, BufferDeallocateNode, Node, NodeType } from '../model/APIData';
import { StringBufferType, isL1BufferType } from '../model/BufferType';
import { BufferFootprint } from '../model/MemoryAllocations';
import { L1_DEFAULT_BANK_COUNT } from '../definitions/L1MemorySize';
import { normaliseDeviceId } from './cbDeviceSlots';
import { getGraphNodeAddress } from './graphNodeParams';

type BufferEventNode = BufferAllocateNode | BufferDeallocateNode;

interface LiveAllocation {
    node: BufferEventNode;
    address: number;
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

interface SnapshotSize {
    address: number;
    size: number;
}

/** The post-op snapshot's L1 size at each device and address, duplicates collapsed to the largest. */
const getSnapshotSizeByKey = (snapshot: readonly BufferData[]): Map<string, SnapshotSize> => {
    const snapshotSizeByKey = new Map<string, SnapshotSize>();

    snapshot.forEach((buffer) => {
        const size = getRecordedSize(buffer.max_size_per_bank);

        if (isL1BufferType(buffer.buffer_type) && size !== null) {
            const key = getDeviceAddressKey(normaliseDeviceId(buffer.device_id), buffer.address);

            snapshotSizeByKey.set(key, {
                address: buffer.address,
                size: Math.max(size, snapshotSizeByKey.get(key)?.size ?? 0),
            });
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
            if (key !== null && address !== null) {
                liveAllocationByKey.set(key, { node, address, footprint, recorded });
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

export interface L1BufferSizes {
    /**
     * Each L1 buffer node's footprint, by node id. Padded pages and uneven shards or banks put more than the even
     * split on a core, so a node takes its own `max_size_per_bank`, else the post-op snapshot's when the operation
     * leaves it live.
     */
    footprintByNodeId: Map<number, BufferFootprint>;
    /**
     * The `max_size_per_bank` each allocation the operation leaves live records on its own node, by address. The
     * snapshot gives an L1 Small buffer its unpadded page size, while the node records the aligned size the allocation
     * reserved (#2774). Only allocations in this operation's graph are here: a buffer an earlier operation allocated
     * has no node to record it. Keyed by address alone, since L1 and L1 Small are disjoint regions and older captures
     * omit a node's `buffer_type`, so L1 addresses are here too. An address live on several devices takes the largest,
     * as `summariseOperationBuffers` collapses the snapshot; a device that records no size there counts at its
     * snapshot size.
     */
    liveRecordedSizeByAddress: Map<number, number>;
}

/** Resolves both from one pairing of the graph's allocations and frees, so the two can't pair them differently. */
export const getL1BufferSizes = (
    graph: readonly Node[],
    snapshot: readonly BufferData[],
    l1BankCount: number | null,
): L1BufferSizes => {
    const { footprintByNodeId, liveAllocationByKey } = pairL1BufferEvents(graph, snapshot, l1BankCount);
    const snapshotSizeByKey = getSnapshotSizeByKey(snapshot);
    const liveRecordedSizeByAddress = new Map<number, number>();
    const recordedKeys = new Set<string>();

    liveAllocationByKey.forEach(({ node, address, recorded }, key) => {
        const size = snapshotSizeByKey.get(key)?.size;

        if (recorded !== null) {
            setLargest(liveRecordedSizeByAddress, address, recorded);
            recordedKeys.add(key);
        } else if (size !== undefined) {
            footprintByNodeId.set(node.id, toFootprint(node.params, size, l1BankCount));
        }
    });

    // At an address some device records, a device with no recorded size of its own keeps its snapshot size, whether
    // its node records none or an earlier operation allocated it, so the largest across devices is resolved per device.
    snapshotSizeByKey.forEach(({ address, size }, key) => {
        if (liveRecordedSizeByAddress.has(address) && !recordedKeys.has(key)) {
            setLargest(liveRecordedSizeByAddress, address, size);
        }
    });

    return { footprintByNodeId, liveRecordedSizeByAddress };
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
