// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import {
    CIRCULAR_BUFFER_ABSENCE_REASONS,
    CircularBufferAbsence,
    getPartialCircularBuffersNote,
} from '../definitions/CircularBufferAbsence';
import { ScopeOutcome } from '../definitions/ScopeOutcome';
import { DeviceOperationNode, Node, NodeType } from '../model/APIData';
import { StringBufferType } from '../model/BufferType';
import { getDeviceOperationName } from './linkableDeviceOperations';
import { getScopeOutcomes } from './scopeOutcomes';

interface CapturedScope {
    node: DeviceOperationNode;
    outcome: ScopeOutcome | undefined;
    hasCircularBuffers: boolean;
    hasFreeAll: boolean;
    isBuiltHere: boolean;
}

const getCapturedScopes = (nodes: Node[], hasRecordedError: boolean): CapturedScope[] => {
    const { closesByIndex, outcomeByStartIndex } = getScopeOutcomes(nodes, hasRecordedError);
    const scopes: CapturedScope[] = [];
    const open: CapturedScope[] = [];

    nodes.forEach((node, index) => {
        closesByIndex.get(index)?.forEach(() => open.pop());

        const innermost = open.at(-1);

        if (node.node_type === NodeType.function_start) {
            const scope = {
                node,
                outcome: outcomeByStartIndex.get(index),
                hasCircularBuffers: false,
                hasFreeAll: false,
                isBuiltHere: false,
            };

            scopes.push(scope);
            open.push(scope);
        } else if (innermost && node.node_type === NodeType.circular_buffer_allocate) {
            innermost.hasCircularBuffers = true;
        } else if (innermost && node.node_type === NodeType.circular_buffer_deallocate_all) {
            innermost.hasFreeAll = true;
        } else if (
            innermost?.hasFreeAll &&
            node.node_type === NodeType.buffer_allocate &&
            node.params?.type === StringBufferType.DRAM
        ) {
            // A new program's launch writes its kernels to DRAM; a cached program's are already there.
            innermost.isBuiltHere = true;
        }
    });

    return scopes;
};

/** Why a scope without circular buffers has none; `null` when it launched nothing. */
const getLaunchAbsence = (
    { node, outcome, hasFreeAll, isBuiltHere }: CapturedScope,
    hasCacheFlag: boolean,
): CircularBufferAbsence | null => {
    const isCacheHit = node.params?.program_cache_hit;

    if (isCacheHit !== undefined) {
        return isCacheHit ? CircularBufferAbsence.CACHED : CircularBufferAbsence.NOT_RECORDED;
    }

    if (getDeviceOperationName(node) === null) {
        return null;
    }

    if (outcome === ScopeOutcome.FAILED) {
        return CircularBufferAbsence.LAUNCH_FAILED;
    }

    if (outcome === ScopeOutcome.UNCLOSED) {
        return CircularBufferAbsence.NOT_RECORDED;
    }

    // Where the flag is written, a free-all without it is a program being destroyed, not a launch.
    if (!hasFreeAll || hasCacheFlag) {
        return null;
    }

    return isBuiltHere ? CircularBufferAbsence.NOT_RECORDED : CircularBufferAbsence.LIKELY_CACHED;
};

/**
 * Why an operation has no circular buffers to show, or that some are missing; `null` when nothing is. #1120
 * Takes the raw graph: `OperationDetails.device_operations` drops an older report's only sign of a cached launch.
 * The agent tools count these launches by a simpler rule, `Summary.unrecorded` in
 * `backend/ttnn_visualizer/agent/circular_buffers.py`, so the two can disagree on an operation.
 */
export const getCircularBufferNote = (nodes: Node[] | null | undefined, hasRecordedError: boolean): string | null => {
    // The backend serves whatever JSON the report stored, so the root may not be an array.
    if (!Array.isArray(nodes) || nodes.length === 0) {
        return CIRCULAR_BUFFER_ABSENCE_REASONS[CircularBufferAbsence.NO_GRAPH];
    }

    const scopes = getCapturedScopes(nodes, hasRecordedError);
    const hasCacheFlag = scopes.some(({ node }) => node.params?.program_cache_hit !== undefined);
    const unrecorded = scopes.filter((scope) => !scope.hasCircularBuffers);
    const recordedCount = scopes.length - unrecorded.length;
    const absences = unrecorded
        .map((scope) => getLaunchAbsence(scope, hasCacheFlag))
        .filter((absence) => absence !== null);

    if (recordedCount > 0) {
        return absences.length > 0
            ? getPartialCircularBuffersNote(recordedCount, recordedCount + absences.length)
            : null;
    }

    if (absences.length === 0) {
        return CIRCULAR_BUFFER_ABSENCE_REASONS[CircularBufferAbsence.NOT_LAUNCHED];
    }

    // Launches in different states share only the sentence that gives no cause.
    const isMixed = new Set(absences).size > 1;

    return CIRCULAR_BUFFER_ABSENCE_REASONS[isMixed ? CircularBufferAbsence.NOT_RECORDED : absences[0]];
};
