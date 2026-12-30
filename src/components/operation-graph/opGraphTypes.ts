// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import type { Edge, Node } from '@xyflow/react';
import type { NodeRelation } from '../../definitions/NodeRelation';
// Type-only, so nothing is imported at runtime and the builder's import of this
// module stays the only real edge between the two.
import type { CandidateEdge } from './opGraphBuilder';

export enum OpGraphNodeType {
    OP = 'opNode',
    /** An operation showing its device operations: same node, nested body. */
    DEVICE_GROUP = 'deviceGroupNode',
    /** One device operation, parented to the operation it belongs to. */
    DEVICE_OP = 'deviceOpNode',
    /** A collapsed repeat-window instance. #1583 */
    BLOCK = 'blockNode',
    /**
     * An unrolled weight fan, holding its members. The fold affordance lives on a
     * collapsed block node, which stops existing the moment the fan is unrolled —
     * so an unrolled fan kept nothing that could fold it again. #2028
     */
    WEIGHT_GROUP = 'weightGroupNode',
}

export enum OpGraphEdgeType {
    OP = 'opEdge',
}

export enum OpGraphWorkerMessageType {
    SET_GRAPH = 'set-graph',
    BUILD = 'build',
    BUILT = 'built',
    ERROR = 'error',
}

// Only what layout needs: the full operation list would clone every tensor's
// dtype, layout and memory config to the worker on each report change.
export interface OpGraphSourceOperation {
    id: number;
    name: string;
    fileIdentifier: string;
    outputs: OpGraphSourceOutput[];
    /**
     * Drives the expander badge. The server's `graph_device_operation_count` from the
     * operation summaries, which mirrors `countDeviceOperations` (held to it by
     * `operationSummariesParity`), so the badge shares a predicate with the subgraph and
     * cannot promise a number expanding contradicts. Not the count of the summary's
     * `device_operation_names`: those are named through `isDeviceOperation`, a
     * deliberately narrower predicate. #2460
     */
    deviceOperationCount: number;
    /** Fingerprint inputs for repeat detection. Absent in older test fixtures. */
    inputShapes?: string[];
    /**
     * An activation fused into this op's matmul rather than emitted as its own op,
     * parsed at the mapping boundary. Carried as the bare name so role detection can
     * treat it like an op leaf; the raw `program_config` string is deliberately not
     * forwarded, since the full argument payload is hundreds of KiB per report and
     * crosses to the worker. #1976
     */
    fusedActivation?: string;
    durationSeconds?: number;
    memoryDeltaBytes?: number;
}

// A single device operation expands into one node with no edges, which says
// nothing the badge hasn't already said — and on a report where most operations
// decompose into exactly one, the badges are the clutter. #1195
const MIN_EXPANDABLE_DEVICE_OPERATIONS = 2;

export const isExpandableOperation = (deviceOperationCount: number): boolean =>
    deviceOperationCount >= MIN_EXPANDABLE_DEVICE_OPERATIONS;

// The device-operation badge's icon; `opGraphLayout` sizes the badge from it. Not
// kept there, because importing the layout module into the badge pulls dagre into
// the main bundle.
export const EXPANDER_ICON_SIZE = 12;

export const EXPANDER_CLASS = 'op-graph-node-expander';

export interface OpGraphSourceOutput {
    /** Already run through `toReadableShape`, so the worker needs no formatters. */
    edgeLabel: string;
    consumers: number[];
    /** Identifies which device operation an edge reaches inside an expanded node. */
    tensorId: number;
}

// One data shape for both kinds, discriminated by the node's `type`. A device
// operation carries the id of the operation it belongs to, so selecting or
// hovering a child answers with its parent rather than with nothing.
export type OpGraphNodeData = {
    operationId: number;
    label: string;
    fileIdentifier: string;
    filterString: string;
    /** 0 when the operation decomposes into nothing the graph would draw. */
    deviceOperationCount: number;
    highlight?: NodeRelation;
    blockInstanceId?: string;
    /** Drives the block's colour, so the three kinds are distinguishable. #1982 */
    blockKind?: OpGraphBlockKind;
    /** Parallel to `memberOperationIds`. */
    memberNames?: string[];
    memberOperationIds?: number[];
    opCount?: number;
    /** A block's stats line. Its sums live on `OpGraphBlockSummary`. */
    metaLine?: string;
    buriedMatchCount?: number;
    /** The slowest-operations rank the node is badged with; `null` for a listed op without perf data. #2085 */
    hotRank?: number | null;
};

export type OpGraphEdgeData = {
    /** 0 for the first edge of a `(source, target)` pair, 1 for its twin. */
    parallelIndex: number;
    // An endpoint may be a device operation nested inside the operation it belongs
    // to, so the operation an edge really joins is carried rather than read off the
    // endpoint id. Everything reasoning about graph topology — the I/O highlight,
    // the critical path, the filter's edge exemption — uses these, and so reads the
    // same whether either end is expanded. #1195
    sourceOperationId: number;
    targetOperationId: number;
};

export type OpGraphFlowNode = Node<OpGraphNodeData, OpGraphNodeType>;
export type OpGraphFlowEdge = Edge<OpGraphEdgeData, OpGraphEdgeType.OP>;

/**
 * A device-operation subgraph, assembled on the main thread when its operation is
 * expanded and shipped with the build request. Ids arrive already namespaced, so
 * the builder places them without knowing how they were derived.
 */
export interface OpGraphDeviceSubgraph {
    operationId: number;
    nodes: { id: string; label: string }[];
    edges: { id: string; source: string; target: string; label: string }[];
    /**
     * Where an edge carrying a given tensor crosses the boundary. An incoming edge
     * lands on the device operation that consumes its tensor and an outgoing one
     * leaves the device operation that produced it, so an expanded node reads as
     * part of the dataflow rather than as a box the arrows stop at.
     */
    entryNodeIdByTensorId: Record<number, string>;
    exitNodeIdByTensorId: Record<number, string>;
    /**
     * Used when a boundary tensor is claimed by no drawn frame, which is the
     * common case on the way out: the operation's own result is registered by the
     * enclosing `ttnn.` frame rather than by the device operation that computed
     * it. A single source or sink is then the only place the edge could attach,
     * so it is a rename rather than a guess. `null` when there is more than one,
     * where anything but the boundary would be inventing a connection.
     */
    entryFallbackNodeId: string | null;
    exitFallbackNodeId: string | null;
}

/**
 * Which detector produced a block. Carried rather than parsed back out of `patternId`,
 * because a prefix check would silently mislabel the next detector someone adds — and
 * the kind decides the colour a reader uses to tell them apart. #1982
 */
export enum OpGraphBlockKind {
    /** A repeated subgraph. #1583 */
    REPEAT = 'repeat',
    /** A span named by its operations' roles. #1976 */
    LAYER = 'layer',
    /** A fan of weight loads feeding one node. #1980 */
    WEIGHTS = 'weights',
}

export interface RepeatBlockInstance {
    kind: OpGraphBlockKind;
    instanceId: string;
    patternId: string;
    label: string;
    patternLabel: string;
    operationIds: number[];
    instanceIndex: number;
    instanceCount: number;
}

export interface OpGraphBlockSummary {
    instanceId: string;
    kind: OpGraphBlockKind;
    operationIds: number[];
    label: string;
    patternLabel: string;
    instanceIndex: number;
    instanceCount: number;
    // Summed once here rather than re-derived by the panel: the node's meta line
    // and the panel's stats are on screen together, so two derivations show up as
    // the two of them disagreeing about one block. #1944
    durationSeconds: number;
    memoryDeltaBytes: number;
}

export interface OpGraphBuiltGraph {
    nodes: OpGraphFlowNode[];
    edges: OpGraphFlowEdge[];
    blocks?: OpGraphBlockSummary[];
    /**
     * Weight fans, kept apart from `blocks` rather than folded into it. `blocks`
     * drives the grouping controls — the fold/unroll-all predicates, the toolbar
     * count, and the set `expandedBlockIds` is seeded from when it is `null` — and a
     * fan in any of those inverts its own default, which is folded-unless-named where
     * a grouping block is unrolled-unless-folded. The panel lookup wants both. #2028
     */
    weightFans?: OpGraphBlockSummary[];
}

// Rebuilt only when the worker delivers a graph, sorted by operation id. The filter
// and prev/next walk this instead of the React Flow `nodes` array, which gets a fresh
// identity on every drag frame. Emission order was close enough to the operation
// sequence to pass for it until a fan's members had to be emitted after their
// container, which put them at the end of the graph. #2028
export interface OpGraphNodeIndexEntry {
    id: string;
    operationId: number;
    name: string;
    /** Parallel to `memberOperationIds`: the filter pairs each name with its id by position. */
    memberNames?: string[];
    memberOperationIds?: number[];
}

/**
 * Which detector supplies the foldable blocks. Mutually exclusive per build, so a
 * region cannot carry two competing identities — the reconciliation question #1953
 * records. #1976
 */
export enum OpGraphGrouping {
    /** Strict repeated subgraphs. #1583 */
    REPEATS = 'repeats',
    /** Semantic spans named by their op roles. #1976 */
    LAYERS = 'layers',
}

export interface OpGraphBuildOptions {
    hideDeallocate: boolean;
    /** Only the expanded operations, so a collapsed graph carries no payload. */
    deviceSubgraphs: OpGraphDeviceSubgraph[];
    /**
     * Which detected instances are unrolled. Absent means nobody has folded
     * anything yet and the graph renders unrolled; an empty array is a deliberate
     * fold-all. Detection describes the graph, it does not decide how to show it.
     * #1583 / #1977
     */
    expandedBlockIds?: readonly string[];
    /** Defaults to `REPEATS`, which is what shipped first. #1976 */
    grouping?: OpGraphGrouping;
    /**
     * Collapse each fan of weight-loading sources into one node. Absent means off so
     * that a build asking for nothing gets the raw graph; the view defaults it on, the
     * way it does for `hideDeallocate`. #1980
     */
    collapseWeightLoads?: boolean;
    /** Worker-only: detection is invariant under fold / device-op expand. */
    detectedBlocks?: RepeatBlockInstance[];
    /**
     * Worker-only, and the same bargain as `detectedBlocks`: the candidate-edge pass is
     * an ops x outputs x consumers walk that the worker already runs once per source
     * for detection, so a caller holding it hands it over rather than making the build
     * repeat it. Derived from `operations` alone, so it varies with nothing else here.
     */
    candidates?: readonly CandidateEdge[];
}

export type OpGraphWorkerInboundMessage =
    | {
          type: OpGraphWorkerMessageType.SET_GRAPH;
          sourceVersion: number;
          operations: OpGraphSourceOperation[];
      }
    | ({
          type: OpGraphWorkerMessageType.BUILD;
          sourceVersion: number;
          requestId: number;
      } & OpGraphBuildOptions);

export type OpGraphWorkerOutboundMessage =
    | {
          type: OpGraphWorkerMessageType.BUILT;
          sourceVersion: number;
          requestId: number;
          graph: OpGraphBuiltGraph;
      }
    | {
          type: OpGraphWorkerMessageType.ERROR;
          requestId: number;
          error: string;
      };
