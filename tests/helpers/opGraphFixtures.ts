// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { QueryClient } from '@tanstack/react-query';
import { fireEvent, screen } from '@testing-library/react';
import { OpGraphBlockAction } from '../../src/definitions/OpGraphBlockAction';
import {
    buildDeviceOperationSubgraph,
    countDeviceOperations,
} from '../../src/components/operation-graph/opGraphDeviceSubgraph';
import { processInputsOutputs } from '../../src/functions/processMemoryAllocations';
import { operationDetailQueryOptions } from '../../src/hooks/useAPI';
import {
    type Node,
    NodeType,
    type OperationDetailsData,
    type OperationRecord,
    type OperationSummary,
} from '../../src/model/APIData';
import type { ReportFolder } from '../../src/definitions/Reports';

/** A record as the graph reads it, carrying the captured graph its detail would answer with. */
export type GraphFixtureOperation = OperationRecord & { device_operations?: Node[] };

export const operation = (
    id: number,
    name: string,
    consumers: number[],
    fileIdentifier = `model.py:${id}`,
): GraphFixtureOperation =>
    ({
        id,
        name,
        rank: 0,
        duration: 0,
        operationFileIdentifier: fileIdentifier,
        // Tensor ids matter once an operation expands: they are how an edge finds
        // the device operation at the far end of the boundary.
        outputs: [{ id: id * 10, shape: 'Shape([1, 32])', consumers }],
        inputs: [],
        arguments: [],
        // The records endpoint always sends both keys; the info panel reads them.
        call_site: null,
        stack_trace_source_file_id: null,
        error: null,
    }) as unknown as GraphFixtureOperation;

// Node ids apart from the frames' 1..n: one captured graph holds every node, and
// `processInputsOutputs` keys them by id. The tensor id an edge names is the param.
const FUNCTION_END_ID_OFFSET = 500;
const TENSOR_NODE_ID_OFFSET = 1000;

const tensorNode = (tensorId: number): Node =>
    ({
        id: TENSOR_NODE_ID_OFFSET + tensorId,
        node_type: NodeType.tensor,
        params: { tensor_id: tensorId, shape: 'Shape([1, 32])' },
        connections: [],
        stacking_level: 0,
    }) as unknown as Node;

/** A chain of device operations, each consuming the tensor the one before it produced. */
const capturedGraph = (...names: string[]): Node[] =>
    names.flatMap((name, index) => {
        const id = index + 1;
        return [
            {
                id,
                node_type: NodeType.function_start,
                params: { name },
                input_tensors: index === 0 ? [] : [TENSOR_NODE_ID_OFFSET + index],
                connections: [FUNCTION_END_ID_OFFSET + id],
                arguments: [],
                stack_trace: [],
                stacking_level: 0,
            } as unknown as Node,
            {
                id: FUNCTION_END_ID_OFFSET + id,
                node_type: NodeType.function_end,
                params: { name },
                connections: [TENSOR_NODE_ID_OFFSET + id],
                stacking_level: 0,
            } as unknown as Node,
            tensorNode(id),
        ];
    });

export const withDeviceOperations = (op: GraphFixtureOperation, names: string[]): GraphFixtureOperation => ({
    ...op,
    device_operations: capturedGraph(...names),
});

/** Each operation's summary, its device operation count taken as the server would. */
export const summariesFor = (operations: readonly GraphFixtureOperation[]): ReadonlyMap<number, OperationSummary> =>
    new Map(
        operations.map((op) => {
            const processedConnections = processInputsOutputs(op.device_operations ?? []);
            const summary: OperationSummary = {
                id: op.id,
                name: op.name,
                rank: op.rank,
                call_site: op.call_site,
                stack_trace_source_file_id: op.stack_trace_source_file_id,
                device_operation_names: processedConnections.map((frame) => String(frame.params.name)),
                graph_device_operation_count: countDeviceOperations({ processedConnections }),
                linkable_device_operations: { starts: [], ends: [] },
                has_error: op.error !== null,
            };
            return [op.id, summary];
        }),
    );

/** The subgraph the view assembles once the operation's detail arrives. */
export const deviceSubgraphOf = (op: GraphFixtureOperation) =>
    buildDeviceOperationSubgraph({ id: op.id, processedConnections: processInputsOutputs(op.device_operations ?? []) });

export const detailFor = (op: GraphFixtureOperation): OperationDetailsData =>
    ({
        ...op,
        stack_trace: null,
        device_operations: op.device_operations ?? [],
        buffers: [],
        buffersSummary: [],
        l1_sizes: [],
    }) as unknown as OperationDetailsData;

/**
 * Puts the detail of every operation with a captured graph in the cache, so expanding
 * one draws it in the same render, as a revisit does.
 */
export const seedOperationDetails = (
    queryClient: QueryClient,
    operations: readonly GraphFixtureOperation[],
    activeProfilerReport: ReportFolder | null = null,
) => {
    for (const op of operations) {
        if (op.device_operations !== undefined) {
            queryClient.setQueryData(operationDetailQueryOptions(op.id, activeProfilerReport).queryKey, detailFor(op));
        }
    }
};

export const queryClientWithDetails = (operations: readonly GraphFixtureOperation[]): QueryClient => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    seedOperationDetails(queryClient, operations);
    return queryClient;
};

export const renderedNode = (id: string) => document.querySelector<HTMLElement>(`.react-flow__node[data-id="${id}"]`);

// Enter and Space on a focused button as a browser sends them; jsdom fires no click for a key.
export const pressEnterOn = (chip: HTMLElement) => {
    chip.focus();
    fireEvent.keyDown(chip, { key: 'Enter' });
    fireEvent.click(chip, { detail: 0 });
    fireEvent.keyUp(chip, { key: 'Enter' });
};

export const pressSpaceOn = (chip: HTMLElement) => {
    chip.focus();
    fireEvent.keyDown(chip, { key: ' ' });
    fireEvent.keyUp(chip, { key: ' ' });
    fireEvent.click(chip, { detail: 0 });
};

// A Blueprint button clicks itself on keyup, so unlike `pressEnterOn` this sends no click of its own.
export const pressEnterOnBlueprintButton = (button: HTMLElement) => {
    button.focus();
    fireEvent.keyDown(button, { key: 'Enter' });
    fireEvent.keyUp(button, { key: 'Enter' });
};

// The toolbar's Expand all or Collapse all, under the default grouping by repeats.
export const blockButton = (action: OpGraphBlockAction) =>
    screen.getByRole('button', { name: `${action} all repeats` });

export const hideDeallocateSwitch = () => screen.getByRole('checkbox', { name: 'Hide deallocate ops' });

export const clickWithPointer = (chip: HTMLElement) => {
    fireEvent.mouseDown(chip);
    fireEvent.click(chip, { detail: 1 });
};
