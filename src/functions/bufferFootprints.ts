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
const isL1BufferEventNode = (node: Node): node is BufferEventNode =>
    (node.node_type === NodeType.buffer_allocate || node.node_type === NodeType.buffer_deallocate) &&
    node.params?.type === StringBufferType.L1;

/** A report's `l1_num_banks` as a bank count: anything but a positive integer is no figure. */
export const normaliseL1BankCount = (value: unknown): number | undefined =>
    typeof value === 'number' && Number.isInteger(value) && value > 0 ? value : undefined;

// An interleaved buffer records no core count: it spreads over every L1 bank, L1_NUM_CORES unless the device says.
const getEvenSplit = (
    { size, num_cores: numCores, type }: BufferEventNode['params'],
    l1BankCount = L1_NUM_CORES,
): BufferFootprint => {
    const cores = parseInt(numCores, 10) || (type === StringBufferType.L1 ? l1BankCount : 1);

    return { perCoreSize: parseInt(size, 10) / cores, numCores: cores };
};

const getDeviceAddressKey = (deviceId: number | undefined, address: number): string => `${deviceId ?? ''}:${address}`;

// A report can write 0, or nothing, where it has no figure.
const getRecordedSize = (value: unknown): number | null => {
    const size = Number(value);

    return Number.isFinite(size) && size > 0 ? size : null;
};

type GetNodeKey = (params: BufferEventNode['params']) => string | null;

/** The post-op snapshot's size for each allocation still live when the graph ends, by node id. */
const getSurvivingSizeByNodeId = (
    graph: readonly Node[],
    snapshot: readonly BufferData[],
    getNodeKey: GetNodeKey,
): Map<number, number> => {
    const snapshotSizeByKey = new Map<string, number>();

    snapshot.forEach((buffer) => {
        const size = getRecordedSize(buffer.max_size_per_bank);

        if (isL1BufferType(buffer.buffer_type) && size !== null) {
            snapshotSizeByKey.set(getDeviceAddressKey(normaliseDeviceId(buffer.device_id), buffer.address), size);
        }
    });

    const liveNodeIdByKey = new Map<string, number>();

    graph.forEach((node) => {
        const key = isL1BufferEventNode(node) ? getNodeKey(node.params) : null;

        if (key === null) {
            return;
        }

        if (node.node_type === NodeType.buffer_allocate) {
            liveNodeIdByKey.set(key, node.id);
        } else {
            liveNodeIdByKey.delete(key);
        }
    });

    const survivingSizeByNodeId = new Map<number, number>();

    liveNodeIdByKey.forEach((nodeId, key) => {
        const size = snapshotSizeByKey.get(key);

        if (size !== undefined) {
            survivingSizeByNodeId.set(nodeId, size);
        }
    });

    return survivingSizeByNodeId;
};

/**
 * Each L1 buffer node's footprint, by node id. Padded pages and uneven shards or banks put more than the even split on
 * a core, so a node takes its own `max_size_per_bank`, else the post-op snapshot's when the operation leaves it live.
 */
export const getL1BufferFootprints = (
    graph: readonly Node[],
    snapshot: readonly BufferData[],
    l1BankCount?: number,
): Map<number, BufferFootprint> => {
    const snapshotDeviceIds = new Set(snapshot.map((buffer) => normaliseDeviceId(buffer.device_id)));
    // Older captures can leave `device_id` off a node, which on one device can only mean that one.
    const soleDeviceId = snapshotDeviceIds.size === 1 ? [...snapshotDeviceIds][0] : undefined;
    const getNodeKey: GetNodeKey = (params) => {
        const address = getGraphNodeAddress(params);

        return address === null
            ? null
            : getDeviceAddressKey(normaliseDeviceId(params.device_id) ?? soleDeviceId, address);
    };
    const survivingSizeByNodeId = getSurvivingSizeByNodeId(graph, snapshot, getNodeKey);
    const liveFootprintByKey = new Map<string, BufferFootprint>();
    const footprintByNodeId = new Map<number, BufferFootprint>();

    graph.forEach((node) => {
        if (!isL1BufferEventNode(node)) {
            return;
        }

        const key = getNodeKey(node.params);
        const evenSplit = getEvenSplit(node.params, l1BankCount);
        // Differs on purpose from Peak composition's `perBankBytes` (l1PeakDecomposition.ts, agent/l1_peak.py): that
        // keeps a recorded 0, and its parity golden pins it, while this follows the L1 Memory plot.
        const recorded = getRecordedSize(node.params.max_size_per_bank) ?? survivingSizeByNodeId.get(node.id) ?? null;
        let footprint = recorded !== null ? { ...evenSplit, perCoreSize: recorded } : evenSplit;

        if (node.node_type === NodeType.buffer_allocate) {
            if (key !== null) {
                liveFootprintByKey.set(key, footprint);
            }
        } else if (key !== null) {
            // A free takes its allocation's footprint, so the running totals balance.
            footprint = liveFootprintByKey.get(key) ?? footprint;
            liveFootprintByKey.delete(key);
        }

        footprintByNodeId.set(node.id, footprint);
    });

    return footprintByNodeId;
};

/** A buffer node's footprint as `getL1BufferFootprints` resolved it, or the even split for a node it does not hold. */
export const getBufferFootprint = (
    node: BufferEventNode,
    footprintByNodeId?: ReadonlyMap<number, BufferFootprint>,
): BufferFootprint => footprintByNodeId?.get(node.id) ?? getEvenSplit(node.params);
