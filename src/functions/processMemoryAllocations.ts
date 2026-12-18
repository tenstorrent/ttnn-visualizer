// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { DeviceOperationNode, Node, NodeType } from '../model/APIData';
import { StringBufferType } from '../model/BufferType';
import {
    AllocationDetails,
    BufferFootprint,
    CBAllocationSummary,
    CBDeviceFanout,
    CBPressureSnapshot,
} from '../model/MemoryAllocations';
import { getBufferFootprint } from './bufferFootprints';
import { cbDeviceKey, createCbSlotKeys } from './cbDeviceSlots';
import { getCoresInRangeList } from './math';
import { ScopeClose, ScopeOutcomes, getScopeOutcomes } from './scopeOutcomes';

// Re-exported for callers that already import it from here. The device and repeat
// bookkeeping this shares with `collapseCbDeviceRows` now lives in `cbDeviceSlots`,
// so the two cannot disagree about a CB's device count. #1879
export { SINGLE_DEVICE_KEY } from './cbDeviceSlots';

// The circular-buffer half is mirrored as `summarise` in
// `backend/ttnn_visualizer/agent/circular_buffers.py`. #2185
//
// Scopes close where `getScopeOutcomes` closes them, so a stray end or a scope a failed
// launch left open cannot unwind the wrong op. A caller that already holds the outcomes
// for `graph` passes them, so both read the same closes. #2099
// L1 buffers count `bufferFootprintByNodeId`'s per-core size, and their even split without one.
export function processMemoryAllocations(
    graph: Node[],
    scopeOutcomes: ScopeOutcomes = getScopeOutcomes(graph, false),
    bufferFootprintByNodeId?: ReadonlyMap<number, BufferFootprint>,
): {
    peakMemoryLoad: number;
    memoryAllocationList: AllocationDetails[];
    cbPressureByOpId: Map<number, CBPressureSnapshot>;
    cbFanout: CBDeviceFanout;
} {
    let peakMemoryLoad = 0;
    const memoryAllocationList: AllocationDetails[] = [];
    const curOpList: { name: string; id: number; deviceId?: string | number }[] = [];
    // Core (0,0) of device 0 is not core (0,0) of device 6; summing the mesh's
    // identical CBs is what inflated every total by the device count. #1844
    const cbBytesByDeviceCore = new Map<string, number>();
    // CBs whose `core_range_set` resolved to no cores.
    const unattributedByDevice = new Map<string, number>();
    // Live CB allocations since the last `circular_buffer_deallocate_all` (or
    // since the DeviceOp started, whichever came last), one entry per CB rather
    // than per device. Mirrors `cbBytesByDeviceCore` so the snapshot can
    // attribute pressure back to specific CB events.
    let liveCBs: CBAllocationSummary[] = [];
    // Lets a later device bump an existing CB's count instead of adding a row.
    let liveCBByIdentity = new Map<string, { summary: CBAllocationSummary; deviceKeys: Set<string> }>();
    // How many times each device has already allocated a given CB, so the key
    // above can separate repeats.
    let cbSlotKeyOf = createCbSlotKeys();
    const cbPressureByOpId = new Map<number, CBPressureSnapshot>();
    const cbFanout: CBDeviceFanout = {
        deviceCountByNodeId: new Map<number, number>(),
        duplicateNodeIds: new Set<number>(),
    };

    const resetLiveCBs = () => {
        liveCBs = [];
        liveCBByIdentity = new Map();
        cbSlotKeyOf = createCbSlotKeys();
    };

    const snapshotCBPressure = (opId: number) => {
        if (liveCBs.length === 0 && cbBytesByDeviceCore.size === 0 && unattributedByDevice.size === 0) {
            return;
        }
        const byCore: Record<string, number> = {};
        let maxBytes = 0;
        for (const [key, bytes] of cbBytesByDeviceCore.entries()) {
            const core = key.slice(key.indexOf('|') + 1);
            const perCore = Math.max(byCore[core] ?? 0, bytes);
            byCore[core] = perCore;
            if (perCore > maxBytes) {
                maxBytes = perCore;
            }
        }
        let unattributedBytes = 0;
        for (const bytes of unattributedByDevice.values()) {
            unattributedBytes = Math.max(unattributedBytes, bytes);
        }
        if (unattributedByDevice.size > 0) {
            byCore['?'] = unattributedBytes;
        }
        // Copied per entry because `deviceCount` stays mutable on the live
        // objects; a snapshot must not change after it is taken.
        cbPressureByOpId.set(opId, {
            byCore,
            maxBytes,
            unattributedBytes,
            allocations: liveCBs.map((cb) => ({ ...cb })),
        });
    };

    let totalBuffer = 0;

    // Maintained at the two places `cbBytesByDeviceCore` changes rather than
    // rescanned per node: the map is read once per graph node but only grows by
    // accumulation and resets wholesale, so a running max is exact. Rescanning
    // cost the device count once the key gained a device. #1844
    //
    // Unattributed bytes are excluded — they have no core attribution so they
    // don't belong in a per-core peak. Mirrors the same exclusion in
    // snapshotCBPressure() so cbPeak and snapshot.maxBytes agree.
    let cbPeakPerCore = 0;

    // Safety net: well-behaved DeviceOps end with `circular_buffer_deallocate_all`,
    // but a kernel can exit with CBs still live, so a close attributes the lingering
    // pressure to the closing op before unwinding it. A scope a failed launch left
    // open takes them only when it allocated one: what is live when something else
    // closes it can be a later scope's, which that scope's free-all left alone. #2099
    const closeScope = ({ endIndex }: ScopeClose) => {
        const ending = curOpList[curOpList.length - 1];
        if (
            ending &&
            liveCBs.length > 0 &&
            !cbPressureByOpId.has(ending.id) &&
            (endIndex !== null || liveCBs.some((cb) => cb.allocateOperationId === ending.id))
        ) {
            snapshotCBPressure(ending.id);
        }
        curOpList.pop();
    };

    let i = 1;
    while (i < graph.length) {
        const index = i;
        const node = graph[i];
        i += 1;
        if (node.node_type === NodeType.function_start) {
            scopeOutcomes.closesByIndex.get(index)?.forEach(closeScope);
            const { name } = node.params;
            curOpList.push({ name, id: node.id, deviceId: node.params.device_id });
        }
        const currentOp = curOpList[curOpList.length - 1];

        // Not from an end: its `device_id` is copied from its own start, and a stray
        // end closes nothing, so it would give the open op another op's device. #2099
        if (node.params?.device_id !== undefined && node.node_type !== NodeType.function_end && curOpList.length > 1) {
            curOpList[curOpList.length - 1].deviceId = node.params.device_id;
        }

        if (node.node_type === NodeType.circular_buffer_allocate) {
            // tracks allocation op for color variance downstream
            if (currentOp) {
                node.params.allocateOperationId = currentOp.id;
                node.params.allocateOperationName = currentOp.name;
            }
            const size = parseInt(node.params.size, 10);
            const cores = getCoresInRangeList(node.params.core_range_set);
            // `globally_allocated='1'` CBs are views into an existing L1
            // sharded buffer (the tensor at the same address), not fresh
            // allocations. Their bytes are already counted in `totalBuffer`;
            // folding them into `cbBytesByCore` would double-count them in
            // both `peakMemoryLoad` and the per-DeviceOp snapshot. Keep the
            // row in `liveCBs` so the modal can still surface and label them.
            // Accepts both the on-wire string form and a numeric form for
            // forward-compat with future tt-metal emit changes. #1651
            const rawGlobalFlag = node.params.globally_allocated as unknown;
            const globallyAllocated = rawGlobalFlag === '1' || rawGlobalFlag === 1;
            const deviceKey = cbDeviceKey(node.params.device_id);
            if (!globallyAllocated) {
                if (cores.length === 0) {
                    unattributedByDevice.set(deviceKey, (unattributedByDevice.get(deviceKey) ?? 0) + size);
                } else {
                    for (const { x, y } of cores) {
                        const k = `${deviceKey}|${x},${y}`;
                        const coreBytes = (cbBytesByDeviceCore.get(k) ?? 0) + size;
                        cbBytesByDeviceCore.set(k, coreBytes);
                        if (coreBytes > cbPeakPerCore) {
                            cbPeakPerCore = coreBytes;
                        }
                    }
                }
            }

            const address = parseInt(node.params.address, 10);
            // Scoped to the enclosing op because `function_end` can snapshot and
            // unwind without a `circular_buffer_deallocate_all` to reset this;
            // unscoped, a later op's device folded onto an already-snapshotted
            // row and moved a count the modal had recorded. Every device's copy
            // of a CB shares one `function_start`, so the collapse still sees
            // them all. #1844
            const identity = `${currentOp?.id}|${address}|${size}|${node.params.core_range_set}|${globallyAllocated}`;
            // A repeat on the same device is a real second allocation, not mesh
            // fan-out, so it needs its own row. Keying by the device's repeat
            // count gives it one, and pairs it with the other devices' repeats
            // instead of letting it displace the first allocation as the row
            // they all collapse onto.
            const identitySlot = cbSlotKeyOf(identity, deviceKey);
            const existing = liveCBByIdentity.get(identitySlot);
            if (existing) {
                existing.deviceKeys.add(deviceKey);
                existing.summary.deviceCount = existing.deviceKeys.size;
                cbFanout.deviceCountByNodeId.set(existing.summary.nodeId, existing.deviceKeys.size);
                cbFanout.duplicateNodeIds.add(node.id);
            } else {
                const summary: CBAllocationSummary = {
                    nodeId: node.id,
                    address,
                    size,
                    numCores: cores.length,
                    coreRangeSet: node.params.core_range_set,
                    cores,
                    allocateOperationId: currentOp?.id,
                    allocateOperationName: currentOp?.name,
                    globallyAllocated,
                    deviceCount: 1,
                };
                liveCBs.push(summary);
                liveCBByIdentity.set(identitySlot, { summary, deviceKeys: new Set([deviceKey]) });
                cbFanout.deviceCountByNodeId.set(node.id, 1);
            }
        }

        if (node.node_type === NodeType.circular_buffer_deallocate_all) {
            // Snapshot before clearing so the modal can recreate the pressure
            // state seen by the just-completed kernel. Attribute to the
            // innermost open function_start — that's the DeviceOp whose CBs
            // are being released — but only when it allocated one of them.
            // In raw capture order a DeviceOp frees before it allocates, so its
            // free releases the previous DeviceOp's CBs, which that one's
            // `function_end` already snapshotted; taken here, they would be
            // attributed to this DeviceOp and keep its own from being
            // snapshotted. The modal passes nodes sorted by
            // `sortDeviceOperationsByBufferDeallocation`, which puts each free
            // after its CBs, so this matters to raw-order callers such as the
            // agent parity golden. #2185
            if (currentOp && liveCBs.some((cb) => cb.allocateOperationId === currentOp.id)) {
                snapshotCBPressure(currentOp.id);
            }
            cbBytesByDeviceCore.clear();
            cbPeakPerCore = 0;
            unattributedByDevice.clear();
            resetLiveCBs();
        }

        if (node.node_type === NodeType.buffer_allocate && node.params.type === StringBufferType.L1) {
            totalBuffer += getBufferFootprint(node, bufferFootprintByNodeId).perCoreSize;
        }

        if (node.node_type === NodeType.function_end) {
            scopeOutcomes.closesByIndex.get(index)?.forEach(closeScope);
        }

        if (node.node_type === NodeType.buffer_deallocate) {
            if (node.params.type === StringBufferType.L1) {
                totalBuffer -= getBufferFootprint(node, bufferFootprintByNodeId).perCoreSize;
            }
        }

        const cbPeak = cbPeakPerCore;

        if (curOpList.length > 0) {
            const obj: AllocationDetails = {
                name: curOpList[curOpList.length - 1].name,
                deviceId: curOpList[curOpList.length - 1].deviceId as number,
                id: node.id,
                type: node.node_type,
                total_cb: cbPeak,
                total_buffer: totalBuffer,
                total_memory: cbPeak + totalBuffer,
            };
            memoryAllocationList.push(obj);
        }

        peakMemoryLoad = Math.max(peakMemoryLoad, cbPeak + totalBuffer);
    }

    scopeOutcomes.closesAtEnd.forEach(closeScope);

    return { peakMemoryLoad, memoryAllocationList, cbPressureByOpId, cbFanout };
}

const isNodeObject = (node: unknown): node is Node => typeof node === 'object' && node !== null && !Array.isArray(node);

export const processInputsOutputs = (graph: Node[]): DeviceOperationNode[] => {
    if (!Array.isArray(graph)) {
        return [];
    }
    const operations: DeviceOperationNode[] = [];
    // A captured graph is the report's own JSON: skip any entry that is not a node object,
    // as the backend's operation summaries do, rather than throw on it. #2460
    const nodeByNodeId = new Map<number, Node>(graph.filter(isNodeObject).map((op) => [op.id, { ...op }]));

    // A field that is not a list, in a hand-edited or corrupt report, joins nothing. #2460
    const listOf = (ids: unknown): number[] => (Array.isArray(ids) ? ids : []);
    const connected = (node: Node): Node[] =>
        listOf(node.connections)
            .map((id) => nodeByNodeId.get(id))
            .filter((n): n is Node => Boolean(n));

    for (const op of nodeByNodeId.values()) {
        if (op.node_type !== NodeType.function_start) {
            // eslint-disable-next-line no-continue
            continue;
        }

        operations.push(op);

        op.inputs = listOf(op.input_tensors)
            .map((id) => nodeByNodeId.get(id))
            .filter((n): n is Node => Boolean(n && n.node_type === NodeType.tensor));

        op.outputs = connected(op)
            .filter((n) => n.node_type === NodeType.function_end)
            .flatMap((end) => connected(end))
            .filter((n): n is Node => n.node_type === NodeType.tensor);
    }

    return operations;
};
