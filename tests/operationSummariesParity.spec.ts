// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { countDeviceOperations } from '../src/components/operation-graph/opGraphDeviceSubgraph';
import { getDeviceOperationNames, getLinkableDeviceOperations } from '../src/functions/linkableDeviceOperations';
import { processInputsOutputs } from '../src/functions/processMemoryAllocations';
import { getCallSiteFrame, parseStackTraceFrames } from '../src/functions/stackTraceSource';
import { Node } from '../src/model/APIData';
import { indexedCases } from './helpers/parityGolden';
import golden from './data/operationSummariesParity.json';

// `GET /api/operation-summaries` derives these from each operation's graph and trace on the
// server (#2460), so the app shell need not download either. test_operation_summaries_parity.py
// wrote this golden from the server's port; holding the app's functions to it fails a change on
// either side. Regenerate with `pnpm run agent:parity-golden`.

interface LinkableAnswer {
    name: string;
    start_node_id: number | null;
}

interface GraphCase {
    graph: unknown[];
    linkable_device_operations: { starts: LinkableAnswer[]; ends: LinkableAnswer[] };
    device_operation_names: string[];
    graph_device_operation_count: number;
}

interface TraceCase {
    trace: string | null;
    call_site: { file: string; line: number; function: string } | null;
    frame_files: string[];
}

// The server sends a missing node id as null; the app's own read leaves it undefined.
const asAnswers = (scopes: { name: string; startNodeId: number }[]): LinkableAnswer[] =>
    scopes.map(({ name, startNodeId }) => ({ name, start_node_id: startNodeId ?? null }));

describe('operation summaries', () => {
    it.each(indexedCases(golden.graphs as GraphCase[]))(
        'graph %i: the linkable device operations match the server',
        (_, { graph, linkable_device_operations: expected }) => {
            const { starts, ends } = getLinkableDeviceOperations(graph as Node[]);

            expect({ starts: asAnswers(starts), ends: asAnswers(ends) }).toEqual(expected);
        },
    );

    it.each(indexedCases(golden.graphs as GraphCase[]))(
        'graph %i: the device operation names match the server',
        (_, { graph, device_operation_names: expected }) => {
            expect(getDeviceOperationNames(graph as Node[])).toEqual(expected);
        },
    );

    it.each(indexedCases(golden.graphs as GraphCase[]))(
        'graph %i: the drawn device operation count matches the server',
        (_, { graph, graph_device_operation_count: expected }) => {
            const processedConnections = processInputsOutputs(graph as Node[]);

            expect(countDeviceOperations({ processedConnections })).toBe(expected);
        },
    );

    it.each(indexedCases(golden.traces as TraceCase[]))(
        'trace %i: the call site matches the server',
        (_, { trace, call_site: expected }) => {
            const frame = getCallSiteFrame(trace);

            expect(frame ? { file: frame.file, line: frame.line, function: frame.function } : null).toEqual(expected);
        },
    );

    // The server looks a stack-source path up only when it is one of these files
    // (`report_references_source_path`), so a frame the app links must be one it finds.
    it.each(indexedCases(golden.traces as TraceCase[]))(
        'trace %i: every frame file matches the server',
        (_, { trace, frame_files: expected }) => {
            const frames = trace === null ? [] : parseStackTraceFrames(trace);

            expect(frames.map(({ file }) => file)).toEqual(expected);
        },
    );
});
