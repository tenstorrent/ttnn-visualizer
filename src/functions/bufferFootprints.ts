// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { BufferAllocateNode, BufferData, BufferDeallocateNode, Node, NodeType } from '../model/APIData';
import { StringBufferType, isL1BufferType } from '../model/BufferType';
import { BufferFootprint } from '../model/MemoryAllocations';
import { L1_NUM_CORES } from '../definitions/L1MemorySize';
import { normaliseDeviceId } from './cbDeviceSlots';
import { getGraphNodeAddress } from './graphNodeParams';

type BufferEventNode = BufferAllocateNode | BufferDeallocateNode;

// tt-metal writes an L1 Small buffer's `type` as 'L1' too.
export const isL1BufferEventNode = (node: Node): node is BufferEventNode =>
    (node.node_type === NodeType.buffer_allocate || node.node_type === NodeType.buffer_deallocate) &&
    node.params?.type === StringBufferType.L1;

const getEvenSplit = ({ size, num_cores: numCores, type }: BufferEventNode['params']): BufferFootprint => {
    const cores = parseInt(numCores, 10) || (type === StringBufferType.L1 ? L1_NUM_CORES : 1);

    return { perCoreSize: parseInt(size, 10) / cores, numCores: cores };
};

// Interleaved buffers record no core count; #2501 sizes them.
const toFootprint = (params: BufferEventNode['params'], recorded: number | null): BufferFootprint => {
    const evenSplit = getEvenSplit(params);

    return parseInt(params.num_cores, 10) > 0 && recorded !== null
        ? { ...evenSplit, perCoreSize: recorded }
        : evenSplit;
};

const getDeviceAddressKey = (deviceId: number | undefined, address: number): string => `${deviceId ?? ''}:${address}`;

// A report can write 0, or nothing, where it has no figure, as the L1 Memory plot reads it. Peak composition's
// `perBankBytes` (l1PeakDecomposition.ts, agent/l1_peak.py) keeps a 0 on purpose; its parity golden pins that.
const getRecordedSize = (value: unknown): number | null => {
    const size = Number(value);

    return Number.isFinite(size) && size > 0 ? size : null;
};

/** The post-op snapshot's L1 size at each device and address, taking the largest of duplicates as L1 pressure does. */
const getSnapshotSizeByKey = (snapshot: readonly BufferData[]): Map<string, number> => {
    const snapshotSizeByKey = new Map<string, number>();

    snapshot.forEach((buffer) => {
        const size = getRecordedSize(buffer.max_size_per_bank);

        if (isL1BufferType(buffer.buffer_type) && size !== null) {
            const key = getDeviceAddressKey(normaliseDeviceId(buffer.device_id), buffer.address);

            snapshotSizeByKey.set(key, Math.max(size, snapshotSizeByKey.get(key) ?? 0));
        }
    });

    return snapshotSizeByKey;
};

/**
 * Each L1 buffer node's footprint, by node id. Padded pages and uneven shards put more than `size / num_cores` on
 * a core, so a node takes its own `max_size_per_bank`, else the post-op snapshot's when the operation leaves it live.
 */
export const getL1BufferFootprints = (
    graph: readonly Node[],
    snapshot: readonly BufferData[],
): Map<number, BufferFootprint> => {
    const snapshotDeviceIds = new Set(snapshot.map((buffer) => normaliseDeviceId(buffer.device_id)));
    // Older captures can leave `device_id` off a node, which on one device can only mean that one.
    const soleDeviceId = snapshotDeviceIds.size === 1 ? [...snapshotDeviceIds][0] : undefined;
    const liveAllocationByKey = new Map<string, { node: BufferEventNode; footprint: BufferFootprint }>();
    const footprintByNodeId = new Map<number, BufferFootprint>();

    graph.forEach((node) => {
        if (!isL1BufferEventNode(node)) {
            return;
        }

        const address = getGraphNodeAddress(node.params);
        const key =
            address === null
                ? null
                : getDeviceAddressKey(normaliseDeviceId(node.params.device_id) ?? soleDeviceId, address);
        let footprint = toFootprint(node.params, getRecordedSize(node.params.max_size_per_bank));

        if (node.node_type === NodeType.buffer_allocate) {
            if (key !== null) {
                liveAllocationByKey.set(key, { node, footprint });
            }
        } else if (key !== null) {
            // A free takes its allocation's footprint, so the running totals balance.
            footprint = liveAllocationByKey.get(key)?.footprint ?? footprint;
            liveAllocationByKey.delete(key);
        }

        footprintByNodeId.set(node.id, footprint);
    });

    const snapshotSizeByKey = getSnapshotSizeByKey(snapshot);

    liveAllocationByKey.forEach(({ node }, key) => {
        const size = snapshotSizeByKey.get(key);

        if (size !== undefined && getRecordedSize(node.params.max_size_per_bank) === null) {
            footprintByNodeId.set(node.id, toFootprint(node.params, size));
        }
    });

    return footprintByNodeId;
};

/** A buffer node's footprint as `getL1BufferFootprints` resolved it, or its even split. */
export const getBufferFootprint = (
    node: BufferEventNode,
    footprintByNodeId?: ReadonlyMap<number, BufferFootprint>,
): BufferFootprint => footprintByNodeId?.get(node.id) ?? getEvenSplit(node.params);
