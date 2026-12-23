// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import {
    Background,
    Controls,
    MarkerType,
    MiniMap,
    type NodeChange,
    ReactFlow,
    ReactFlowProvider,
    type Viewport,
    useEdgesState,
    useNodesState,
    useReactFlow,
    useStoreApi,
} from '@xyflow/react';
import { type UseQueryResult, useQueries, useQueryClient } from '@tanstack/react-query';
import type { AxiosError } from 'axios';
import classNames from 'classnames';
import { useAtom, useAtomValue } from 'jotai';
import {
    type CSSProperties,
    type MouseEvent as ReactMouseEvent,
    memo,
    useCallback,
    useEffect,
    useLayoutEffect,
    useMemo,
    useRef,
    useState,
} from 'react';
import { GraphFilterMode } from '../../definitions/GraphFilterMode';
import { NodeRelation } from '../../definitions/NodeRelation';
import { PerfOverlayStatus } from '../../definitions/PerfOverlayStatus';
import { toReadableShape } from '../../functions/formatting';
import { buildGraphFilterMatcher } from '../../functions/graphFilterMatcher';
import isFocusOnPage from '../../functions/isFocusOnPage';
import { createToast } from '../../functions/createToastNotification';
import { ToastType } from '../../definitions/ToastType';
import type { OperationDetailsData, OperationRecord, OperationSummary } from '../../model/APIData';
import { operationDetailQueryOptions } from '../../hooks/useAPI';
import type { PerfOverlaySource } from '../../functions/perfOverlay';
import { type ReportScope, isSameReportScope } from '../../definitions/ReportScope';
import {
    activePerformanceReportAtom,
    activeProfilerReportAtom,
    criticalPathScopeAtom,
    hotOpsMarkingAtom,
    isHotOpsEnabledAtom,
} from '../../store/app';
import type { GraphOpFilterHandle } from '../GraphOpFilter';
import LoadingSpinner from '../LoadingSpinner';
import PerfOverlayLegend from '../perf-overlay/PerfOverlayLegend';
import CriticalPathAnnotation from './CriticalPathAnnotation';
import OpGraphBlockNode from './OpGraphBlockNode';
import OpGraphDeviceGroupNode from './OpGraphDeviceGroupNode';
import OpGraphWeightGroupNode from './OpGraphWeightGroupNode';
import OpGraphDeviceOpNode from './OpGraphDeviceOpNode';
import OpGraphEdge from './OpGraphEdge';
import OpGraphHotOpsPanel from './OpGraphHotOpsPanel';
import OpGraphInfoPanel from './OpGraphInfoPanel';
import { buildHotOpRows, buildHotRankByNodeId, getMarkedHotOpRanks } from './opGraphHotOps';
import OpGraphNode from './OpGraphNode';
import OpGraphToolbar from './OpGraphToolbar';
import { buildDeviceOperationSubgraphFromDetail } from './opGraphDeviceSubgraph';
import {
    OpGraphBlockExpansionContext,
    type OpGraphBlockToggleOptions,
    OpGraphExpansionContext,
    OpGraphLoadingOperationsContext,
    type OpGraphToggleOptions,
} from './opGraphExpansionContext';
import {
    buildOpGraphPerfOverlay,
    buildRenderedPerfStyling,
    getPerfColorForNs,
    getPerfHoverLabel,
    getRenderedPerfRange,
} from './opGraphPerfOverlay';
import { EMPTY_CRITICAL_PATH, findCriticalPath } from './opGraphCriticalPath';
import {
    type GraphBounds,
    NO_SIDE_INSET,
    type PaneSideInset,
    REVEALED_NODE_CLASS,
    SIDE_CLASS,
    SIDE_STRETCHED_CLASS,
    absolutePositionsOf,
    boundsOfNodes,
    centerPanShift,
    entryViewport,
    intersectsPane,
    revealPanShift,
} from './opGraphRevealPan';
import { buildPositionByOperationId, getAdjacentOperationIds } from './opGraphNavigation';
import { tensorBytes } from '../../functions/math';
import { useOpGraphLayoutWorker } from './useOpGraphLayoutWorker';
import {
    EXPANDER_CLASS,
    type OpGraphBlockSummary,
    type OpGraphBuildOptions,
    type OpGraphBuiltGraph,
    type OpGraphDeviceSubgraph,
    OpGraphEdgeType,
    type OpGraphFlowEdge,
    type OpGraphFlowNode,
    type OpGraphNodeIndexEntry,
    OpGraphNodeType,
    type OpGraphSourceOperation,
} from './opGraphTypes';
import { fusedActivationOf } from './opGraphFusedActivation';
import { GRAPH_ZOOM_VAR, getQuantisedGraphZoom } from './opGraphZoom';
import { fanIdOf, fanIdsCovering, weightFanMembersOf } from './opGraphWeightFans';
import { type MemberBearingNode, summariseMemberDeviceTime } from './opGraphMemberTime';
import { OpGraphGrouping } from './opGraphTypes';
import 'styles/components/OperationGraphReactFlow.scss';

const NODE_TYPES = {
    [OpGraphNodeType.OP]: OpGraphNode,
    [OpGraphNodeType.DEVICE_GROUP]: OpGraphDeviceGroupNode,
    [OpGraphNodeType.DEVICE_OP]: OpGraphDeviceOpNode,
    [OpGraphNodeType.BLOCK]: OpGraphBlockNode,
    [OpGraphNodeType.WEIGHT_GROUP]: OpGraphWeightGroupNode,
    // Total, and checked as such: a node type with no renderer falls back to React
    // Flow's default and draws as an unstyled box, which is a runtime surprise where
    // this is a compile error. `BLOCK_KIND_CLASS` keys its enum the same way.
} satisfies Record<OpGraphNodeType, unknown>;
const EDGE_TYPES = { [OpGraphEdgeType.OP]: OpGraphEdge };

const EDGE_MARKER = { type: MarkerType.ArrowClosed, width: 18, height: 18 } as const;

const nodeHoldingOperation = (nodes: readonly OpGraphFlowNode[], operationId: number) =>
    nodes.find(
        (node) =>
            node.data.operationId === operationId || (node.data.memberOperationIds?.includes(operationId) ?? false),
    );

const focusToggledNode = (container: HTMLElement | null, nodeId: string, toExpander: boolean) => {
    // The reader moved focus on while the graph rebuilt.
    if (!isFocusOnPage()) {
        return;
    }
    // Compared rather than interpolated into a selector, so no id can make the query throw.
    const node = [...(container?.querySelectorAll<HTMLElement>('.react-flow__node') ?? [])].find(
        (element) => element.dataset.id === nodeId,
    );
    const expander = toExpander ? node?.querySelector<HTMLElement>(`.${EXPANDER_CLASS}`) : null;
    (expander ?? node)?.focus({ preventScroll: true });
};

const sourceOperationIdOf = (edge: OpGraphFlowEdge): number | undefined => edge.data?.sourceOperationId;
const targetOperationIdOf = (edge: OpGraphFlowEdge): number | undefined => edge.data?.targetOperationId;

const isInternalDeviceEdge = (edge: OpGraphFlowEdge): boolean =>
    sourceOperationIdOf(edge) === targetOperationIdOf(edge);

const operationNodeIdOf = (
    operationId: number | undefined,
    nodeIdByOperationId: ReadonlyMap<number, string>,
): string | null => {
    if (operationId === undefined) {
        return null;
    }
    return nodeIdByOperationId.get(operationId) ?? String(operationId);
};

const operationBoundaryOf = (
    edge: OpGraphFlowEdge,
    nodeIdByOperationId: ReadonlyMap<number, string>,
): { source: string; target: string } | null => {
    if (isInternalDeviceEdge(edge)) {
        return null;
    }
    const source = operationNodeIdOf(sourceOperationIdOf(edge), nodeIdByOperationId);
    const target = operationNodeIdOf(targetOperationIdOf(edge), nodeIdByOperationId);
    if (source === null || target === null) {
        return null;
    }
    return { source, target };
};

const bothEndsMatched = (
    edge: OpGraphFlowEdge,
    matchedIds: ReadonlySet<string>,
    nodeIdByOperationId: ReadonlyMap<number, string>,
): boolean => {
    const source = operationNodeIdOf(sourceOperationIdOf(edge), nodeIdByOperationId);
    const target = operationNodeIdOf(targetOperationIdOf(edge), nodeIdByOperationId);
    return source !== null && target !== null && matchedIds.has(source) && matchedIds.has(target);
};

// A large report only fits at extreme zoom-out; 3 caps zoom-in as vis did.
const MAX_ZOOM = 3;
const MIN_ZOOM = 0.02;
// Matches MLIR's `localJump`: stepping through matches retargets the tween on
// every press, so a longer one never settles and the camera reads as lagging.
const FOCUS_DURATION_MS = 200;

// The applied query lags the input so the match → style → React Flow diff chain
// doesn't run per keystroke. Clearing bypasses it to keep Escape instant.
const FILTER_DEBOUNCE_MS = 120;
// Session-scoped: survives a reload without leaking across browser sessions.
const FILTER_MODE_STORAGE_KEY = 'opGraphFilterMode';

interface OpGraphMatches {
    ids: Set<string>;
    operationIdsInOrder: number[];
    hiddenMatchCount: number;
    buriedCountById: Map<string, number>;
}

/**
 * Whether a weight fan's container encloses a filter match.
 *
 * It can never match on its own: it is chrome, deliberately absent from the index
 * the matches are computed over, so `matchedIds` will never hold its id. Asking the
 * id for its membership is the only route left, and it is the one the id was made
 * legible for. Only ever called for a container, of which at most a handful are on
 * screen -- unrolled fans -- so the decode is not on any hot path.
 */
const fanContainerEnclosesMatch = (nodeId: string, matchedIds: ReadonlySet<string>): boolean => {
    const members = weightFanMembersOf(nodeId);
    return members !== null && members.some((member) => matchedIds.has(String(member)));
};

// Shared so an idle filter yields one stable identity instead of a fresh empty
// set per render, which would invalidate every memo downstream.
const EMPTY_MATCHES: OpGraphMatches = {
    ids: new Set<string>(),
    operationIdsInOrder: [],
    hiddenMatchCount: 0,
    buriedCountById: new Map<string, number>(),
};

// Same reason: resetting expansion to a fresh set would rebuild the graph even
// when nothing was expanded to begin with.
const NOTHING_EXPANDED: ReadonlySet<number> = new Set<number>();
const NOTHING_EXPANDED_BLOCKS: ReadonlySet<string> = new Set<string>();

// The build option is absent while nothing has been folded, which renders unrolled.
// `EMPTY_BLOCK_IDS` keeps a fold-all stable by reference so the memo below doesn't
// hand the worker a new array for an unchanged decision. #1977
const foldDecisionToOption = (decision: ReadonlySet<string> | null): readonly string[] | undefined => {
    if (decision === null) {
        return undefined;
    }
    return decision.size === 0 ? EMPTY_BLOCK_IDS : [...decision];
};
// Collapse all and a grouping switch both mean "fold what this detector found", not
// "fold everything": the set also holds weight-fan ids, which the grouping controls
// do not own and for which absence means folded rather than unrolled. Replacing the
// set outright re-folded a fan the user had opened — the mirror of the bug
// `expandAllBlocks` unions to avoid. Returns `previous` unchanged when there was
// nothing of this detector's to drop, so an unchanged decision doesn't rebuild. #1980
const withoutGroupingBlocks = (
    previous: ReadonlySet<string> | null,
    groupingBlockIds: ReadonlySet<string>,
): ReadonlySet<string> => {
    if (previous === null) {
        return NOTHING_EXPANDED_BLOCKS;
    }
    const next = new Set<string>();
    for (const instanceId of previous) {
        if (!groupingBlockIds.has(instanceId)) {
            next.add(instanceId);
        }
    }
    return next.size === previous.size ? previous : next;
};

// `null` is "nothing has been folded", so the grouping blocks are materialised before one owner is
// named, or naming it would fold every other block. Shared by the row and URL unrolls. #1977, #2086
const withOwnerUnrolled = (
    previous: ReadonlySet<string> | null,
    groupingBlocks: readonly OpGraphBlockSummary[],
    ownerId: string,
    extraIds: readonly string[] = [],
): Set<string> => new Set([...(previous ?? groupingBlocks.map((entry) => entry.instanceId)), ownerId, ...extraIds]);

const NO_BLOCKS: OpGraphBlockSummary[] = [];

/**
 * Re-expresses an all-unrolled decision against the instances a rebuild produced.
 *
 * Only fires when every instance the previous detection found was unrolled, which
 * is the one decision whose id list is incidental — every other set names specific
 * instances the reader chose, and those are left exactly as they are so a surviving
 * id keeps its state. Returns `previous` unchanged otherwise, including when no
 * decision has been made (`null` already renders unrolled).
 */
const carryUnrollAll = (
    previous: ReadonlySet<string> | null,
    previousBlocks: readonly OpGraphBlockSummary[],
    nextBlocks: readonly OpGraphBlockSummary[],
): ReadonlySet<string> | null => {
    if (previous === null || previousBlocks.length === 0) {
        return previous;
    }
    if (!previousBlocks.every((block) => previous.has(block.instanceId))) {
        return previous;
    }
    const next = new Set(previous);
    for (const block of nextBlocks) {
        next.add(block.instanceId);
    }
    return next.size === previous.size ? previous : next;
};

// Folding a block makes its members' device-op expansions unreachable, so they are
// dropped with it. Shared by the places that fold on a deliberate ask: one block,
// all blocks, and a grouping switch.
const withoutBlockMembers = (
    expandedOperationIds: ReadonlySet<number>,
    blocks: readonly OpGraphBlockSummary[],
): Set<number> => {
    const remaining = new Set(expandedOperationIds);
    for (const block of blocks) {
        for (const memberOpId of block.operationIds) {
            remaining.delete(memberOpId);
        }
    }
    return remaining;
};
const NO_DEVICE_SUBGRAPHS: OpGraphDeviceSubgraph[] = [];
const EMPTY_NODE_ID_BY_OP = new Map<number, string>();
// Every expander reads the loading set through context, so an expand or collapse that leaves
// nothing loading keeps this identity rather than re-rendering each of them. #2460
const NO_LOADING_OPERATION_IDS: ReadonlySet<number> = new Set();
const EMPTY_BLOCK_IDS: string[] = [];

const areSameBlockSummaries = (left: OpGraphBlockSummary[], right: OpGraphBlockSummary[]): boolean => {
    if (left === right) {
        return true;
    }
    if (left.length !== right.length) {
        return false;
    }
    return left.every((block, index) => {
        const other = right[index];
        return (
            block.instanceId === other.instanceId &&
            block.label === other.label &&
            block.operationIds.length === other.operationIds.length &&
            block.operationIds.every((id, idIndex) => id === other.operationIds[idIndex])
        );
    });
};

const SELECTED_NODE_CLASS = 'op-graph-node-selected';

// Filter dimming is a container rule with an exemption for the matched set,
// rather than an opacity on each non-match. React Flow diffs elements by object
// identity, so dressing the ~500 non-matches would hand it a new object for
// every one of them on each drag frame; the matched set is normally a handful.
const FILTERING_CLASS = 'op-graph-filtering';
const MATCHED_NODE_CLASS = 'op-graph-node-match';
const MATCHED_EDGE_CLASS = 'op-graph-edge-match';

const NODE_CLASS_BY_RELATION: Record<NodeRelation, string> = {
    [NodeRelation.Input]: 'op-graph-node-input',
    [NodeRelation.Output]: 'op-graph-node-output',
};

const EDGE_CLASS_BY_RELATION: Record<NodeRelation, string> = {
    [NodeRelation.Input]: 'op-graph-edge-input',
    [NodeRelation.Output]: 'op-graph-edge-output',
};

// Off-path edges dim from the container for the same identity reason as the
// filter above; only the path itself gets per-element classes. #1613
// Marks the nodes a structural toggle just produced, so an expand or fold is
// visibly *something appearing* rather than the graph rearranging itself. Cleared
// on a timer: it answers "where did it go", which stops being a question once the
// user has seen the answer. #1944
const CRITICAL_PATH_CLASS = 'op-graph-critical-path';
const CRITICAL_PATH_NODE_CLASS = 'op-graph-node-critical-path';
const CRITICAL_PATH_EDGE_CLASS = 'op-graph-edge-critical-path';
const DIM_UNRELATED_EDGES_CLASS = 'op-graph-dim-unrelated-edges';

// Closed mid-build so the panel can't describe an operation the graph being laid out is about to drop.
const isDetailsPanelOpen = (selectedOperationId: number | null, isBuilding: boolean): selectedOperationId is number =>
    selectedOperationId !== null && !isBuilding;

// Down the pane while an op is selected, held through a build so the list keeps its height while
// the details are closed. #2088
const isSideStretchedFor = (selectedOperationId: number | null): boolean => selectedOperationId !== null;

/** Where an expanded operation's detail stands. */
enum ExpandedDetailState {
    READY = 'ready',
    /** Being fetched, including a refetch after an earlier failure. */
    LOADING = 'loading',
    FAILED = 'failed',
}

/** The toast for expanded operations whose device operations could not be read. #2460 */
const getDetailFailureMessage = (operationIds: readonly number[]): string =>
    `Could not load the device operations of operation ${operationIds.join(', ')}.`;

/** The operation a viewport anchor was armed on; `NaN` for a device-operation node's id. */
const getAnchoredOperationId = (anchor: { nodeId: string }): number => Number(anchor.nodeId);

interface ExpandedDetails {
    /**
     * The details that have arrived, by operation id. A plain object, not a map or an array:
     * `useQueries` shares a combined value structurally, which keeps a plain object's identity
     * while its details are the same, and compares an id's detail only with the same id's, so
     * an expand still waiting on its detail changes nothing downstream and a collapse walks no
     * other operation's payload.
     */
    detailsById: Record<number, OperationDetailsData>;
    /** One per query, in query order. */
    states: ExpandedDetailState[];
}

const getDetailState = ({ isSuccess, isError, fetchStatus }: UseQueryResult<OperationDetailsData, AxiosError>) => {
    if (isSuccess) {
        return ExpandedDetailState.READY;
    }
    // A failed query refetches when it is expanded again, reporting its error until then.
    return isError && fetchStatus === 'idle' ? ExpandedDetailState.FAILED : ExpandedDetailState.LOADING;
};

/** Module-level, so `useQueries` keeps one combine and reruns it only when a result changes. */
const combineExpandedDetails = (results: UseQueryResult<OperationDetailsData, AxiosError>[]): ExpandedDetails => {
    const detailsById: Record<number, OperationDetailsData> = {};
    for (const { data } of results) {
        if (data !== undefined) {
            detailsById[data.id] = data;
        }
    }
    return { detailsById, states: results.map(getDetailState) };
};

interface OperationGraphReactFlowProps {
    operationList: OperationRecord[];
    /** Each operation's summary, for the device operations it names and the graph draws. #2460 */
    summaryById: ReadonlyMap<number, OperationSummary>;
    operationId?: number;
    perfRows?: PerfOverlaySource[];
    isPerfReportLoaded?: boolean;
}

interface PerfHover extends MemberBearingNode {
    x: number;
    y: number;
}

interface StyledNodeCacheEntry {
    className: string | undefined;
    perfStyle: CSSProperties | undefined;
    styled: OpGraphFlowNode;
}

const OperationGraphInner = ({
    operationList,
    summaryById,
    operationId,
    perfRows,
    isPerfReportLoaded = false,
}: OperationGraphReactFlowProps) => {
    const [nodes, setNodes, onNodesChange] = useNodesState<OpGraphFlowNode>([]);
    const [edges, setEdges, onEdgesChange] = useEdgesState<OpGraphFlowEdge>([]);
    const [selectedOperationId, setSelectedOperationId] = useState<number | null>(operationId ?? null);
    const [nodeIndex, setNodeIndex] = useState<OpGraphNodeIndexEntry[]>([]);
    // The edge set as built, kept apart from React Flow's edge state: that array is
    // replaced by `applyEdgeChanges` on every edge selection, which cannot change
    // the graph's shape. Anything deriving from the graph's topology reads this, so
    // selecting an edge doesn't pay for a traversal. #1613
    const [builtEdges, setBuiltEdges] = useState<OpGraphFlowEdge[]>([]);
    const [hideDeallocate, setHideDeallocate] = useState(true);
    const [isDimUnrelatedEdges, setIsDimUnrelatedEdges] = useState(false);
    // Local like the perf overlay rather than an atom: expansion describes a
    // reading position in one graph, and the MLIR view scopes its own namespace
    // expansion the same way. #1195
    const [expandedOperationIds, setExpandedOperationIds] = useState<ReadonlySet<number>>(NOTHING_EXPANDED);
    // `null` is "nobody has folded anything yet", which renders unrolled. A Set is a
    // decision the user made, and an empty one folds every instance. Detection
    // describes the graph; it does not get to decide how the graph opens. #1977
    const [expandedBlockIds, setExpandedBlockIds] = useState<ReadonlySet<string> | null>(null);
    const [detectedBlocks, setDetectedBlocks] = useState<OpGraphBlockSummary[]>(NO_BLOCKS);
    // Deliberately not merged into `detectedBlocks`: that array drives the grouping
    // controls and the seed for `expandedBlockIds`, and a fan in either inverts its
    // own fold default. The panel lookup and the fold gesture below read both. #2028
    const [weightFans, setWeightFans] = useState<OpGraphBlockSummary[]>(NO_BLOCKS);
    // A view preference like `hideDeallocate`, so it survives a report change: someone
    // comparing two reports by layer does not want the mode reset under them. #1976
    const [grouping, setGrouping] = useState<OpGraphGrouping>(OpGraphGrouping.REPEATS);
    // On, like `Hide deallocate ops`: both hide plumbing rather than restructure the
    // model, which is the distinction #1977 draws about defaults. #1980
    const [collapseWeightLoads, setCollapseWeightLoads] = useState(true);
    const [nodeIdByOperationId, setNodeIdByOperationId] = useState<ReadonlyMap<number, string>>(EMPTY_NODE_ID_BY_OP);
    const [isPerfOverlayEnabled, setIsPerfOverlayEnabled] = useState(false);
    const [criticalPathScope, setCriticalPathScope] = useAtom(criticalPathScopeAtom);
    const [isHotOpsEnabled, setIsHotOpsEnabled] = useAtom(isHotOpsEnabledAtom);
    const hotOpsMarking = useAtomValue(hotOpsMarkingAtom);
    const [perfHover, setPerfHover] = useState<PerfHover | null>(null);
    const [filterQuery, setFilterQuery] = useState('');
    const [appliedFilterQuery, setAppliedFilterQuery] = useState('');
    const [filterMode, setFilterMode] = useState<GraphFilterMode>(() => {
        const stored = sessionStorage.getItem(FILTER_MODE_STORAGE_KEY);
        return stored === GraphFilterMode.REGEX ? GraphFilterMode.REGEX : GraphFilterMode.SUBSTRING;
    });
    const [currentMatchIndex, setCurrentMatchIndex] = useState<number | null>(null);
    // Navigating between `/graphtree/:operationId` URLs keeps this component
    // mounted, so the incoming id has to be adopted rather than only seeding the
    // initial state. Adjusting during render instead of in an effect avoids a
    // pass where the panel still describes the operation we just left.
    const [adoptedOperationId, setAdoptedOperationId] = useState(operationId);
    if (operationId !== adoptedOperationId) {
        setAdoptedOperationId(operationId);
        if (operationId !== undefined) {
            setSelectedOperationId(operationId);
        }
    }
    const filterRef = useRef<GraphOpFilterHandle>(null);
    const containerRef = useRef<HTMLDivElement>(null);
    const containerBoundsRef = useRef<DOMRect | null>(null);
    // A singleton for the component's lifetime rather than a ref, since the
    // styling pass reads it during render and never replaces it.
    const [styledNodeCache] = useState(() => new WeakMap<OpGraphFlowNode, StyledNodeCacheEntry>());
    // Subgraphs are derived on expansion, so a collapse and a second look costs
    // nothing. `null` is a real entry — an operation whose frames produce nothing
    // worth drawing — so misses are distinguished by `undefined`.
    const [deviceSubgraphCache] = useState(() => new Map<number, OpGraphDeviceSubgraph | null>());
    // Expanding grows a node, which moves every node Dagre packs around it. Held
    // from the toggle until the rebuilt graph commits, then spent translating the
    // viewport so the operation stays under the cursor that opened it — otherwise
    // the graph appears to jump and the user loses their place. Scoped to the
    // report it was armed for so a swap cannot spend it against a same-id node.
    const pendingViewportAnchorRef = useRef<{
        nodeId: string;
        fallbackNodeId: string;
        paneX: number;
        paneY: number;
        reportScope: ReportScope;
        /** A keyboard toggle: the node anchored on takes focus from the chip that unmounted. */
        takesFocus: boolean;
    } | null>(null);
    // Armed by a toggle and spent once the rebuilt graph commits, alongside the
    // anchor above: which nodes to light up, and to pan into view if the rebuild
    // put them outside it. #1944
    const pendingRevealRef = useRef<{ nodeIds: Set<string>; reportScope: ReportScope } | null>(null);
    // The anchor and the reveal travel together: whatever drops one drops both.
    const dropPendingViewportIntent = useCallback(() => {
        pendingViewportAnchorRef.current = null;
        pendingRevealRef.current = null;
    }, []);
    const [revealedNodeIds, setRevealedNodeIds] = useState<Set<string> | null>(null);
    const [revealedOperationId, setRevealedOperationId] = useState<number | null>(null);
    // Framed once per profiler report — the only one the layout depends on — and
    // nothing else may move the viewport unasked. A path, not a flag: a flag would need
    // clearing during render, which `react-hooks/refs` forbids. #2007
    // `undefined` is "not framed yet": `null` is a legitimate path (no profiler report
    // selected), so it cannot double as the sentinel.
    const framedProfilerPathRef = useRef<string | null | undefined>(undefined);
    const pendingEntryFrameRef = useRef<number | null>(null);
    // Set by the entry frame, consumed by the empty-pane guard below. The guard
    // cannot read `pendingEntryFrameRef` for this: the frame clears it before
    // returning, and both effects run on the same commit with the guard second, so
    // by then it always says "no frame pending". #2008
    const justFramedRef = useRef(false);
    // Armed in `onBuilt`, where a rebuild is a known fact, and consumed on the
    // nodes commit that follows it. Every other mover here is armed that way; the
    // empty-pane guard keyed on `nodes` changing instead, and `nodes` changes for
    // reasons that are not rebuilds — React Flow replaces the array again once it
    // has measured the new nodes, a frame or two after mount and so still inside
    // the tween, where `getViewport` is short of where the frame is taking it.
    // Guarding that with a longer-lived flag would mean reasoning about tween
    // duration; arming it like everything else means the question never arises.
    const pendingEmptyPaneCheckRef = useRef(false);
    // The op the URL last moved to, so a rebuild does not pan back to it.
    const focusedUrlOperationRef = useRef<number | null>(null);
    // Spent by the commit that changes the selection, so the pan measures the column it lays out. #2137
    const pendingSelectionPanRef = useRef<number | null>(null);
    const { getInternalNode, getViewport, setViewport } = useReactFlow<OpGraphFlowNode, OpGraphFlowEdge>();
    const flowStore = useStoreApi();

    // Path, not the `ReportFolder` object: a rebuilt-but-equivalent object would
    // otherwise read as a report swap. Matches the report-scoped query keys.
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const profilerReportPath = activeProfilerReport?.path ?? null;
    const performanceReportPath = useAtomValue(activePerformanceReportAtom)?.path ?? null;

    const reportScope = useMemo<ReportScope>(
        () => ({ profiler: profilerReportPath, performance: performanceReportPath }),
        [profilerReportPath, performanceReportPath],
    );

    // Intent is scoped to the report it was enabled for — another report has a
    // different ramp and linked set. Adjusted during render like
    // `adoptedOperationId` above; an effect would commit one frame still
    // encoding the old ramp. #1880
    const [overlayReportScope, setOverlayReportScope] = useState<ReportScope>(reportScope);
    if (!isSameReportScope(overlayReportScope, reportScope)) {
        setOverlayReportScope(reportScope);
        setIsPerfOverlayEnabled(false);
        setPerfHover(null);
        // Operation ids restart per report, so a surviving expansion would open
        // whichever unrelated operation now answers to that id.
        setExpandedOperationIds(NOTHING_EXPANDED);
        setExpandedBlockIds(null);
        setDetectedBlocks(NO_BLOCKS);
        // Beside `detectedBlocks` for the same reason, and load-bearing since the
        // URL reveal below learned to ask fans: the gate there is "a build has
        // landed", and fans left over from the previous report answer it with the
        // previous report's operation ids. The latch fires once, so it would be spent
        // on a fan that no longer exists before the real build arrived. #2028
        setWeightFans(NO_BLOCKS);
        setNodeIdByOperationId(EMPTY_NODE_ID_BY_OP);
        setRevealedOperationId(null);
        deviceSubgraphCache.clear();
    }

    // The atom carries the scope it was enabled for, so a swap invalidates the
    // intent by not matching it — no stale frame to close, and no render-phase
    // write to a shared atom. #1613
    const isCriticalPathEnabled = criticalPathScope !== null && isSameReportScope(criticalPathScope, reportScope);

    // Forgetting, not resetting: the read above already ignores a scope that
    // doesn't match, so this only stops a return trip from reviving the switch —
    // the overlay's behaviour. Effect timing is unobservable for the same reason.
    useEffect(() => {
        if (criticalPathScope !== null && !isSameReportScope(criticalPathScope, reportScope)) {
            setCriticalPathScope(null);
        }
    }, [criticalPathScope, reportScope, setCriticalPathScope]);

    const selectedOperationIdRef = useRef(selectedOperationId);
    useEffect(() => {
        selectedOperationIdRef.current = selectedOperationId;
    }, [selectedOperationId]);

    // Read by `onBuilt` to compare the detection it is replacing against the one it
    // was handed. Through a ref rather than the dependency array: `onBuilt` listing
    // `detectedBlocks` would give it a new identity on every detection, and the
    // build effect depends on its stability — that loop is what the comment on
    // `setDetectedBlocks` is guarding.
    const detectedBlocksRef = useRef(detectedBlocks);
    useEffect(() => {
        detectedBlocksRef.current = detectedBlocks;
    }, [detectedBlocks]);

    const sourceOperations = useMemo<OpGraphSourceOperation[]>(
        () =>
            operationList.map((operation) => ({
                id: operation.id,
                name: operation.name,
                fileIdentifier: operation.operationFileIdentifier,
                outputs: operation.outputs.map((tensor) => ({
                    edgeLabel: toReadableShape(tensor.shape),
                    consumers: tensor.consumers,
                    tensorId: tensor.id,
                })),
                // Counted on the server with the same predicate the subgraph is built
                // from, rather than from `device_operation_names`, which the details
                // panel lists and which screens out the `Tensor::` frames the graph
                // draws. No graph is downloaded until an operation is expanded. #2460
                deviceOperationCount: summaryById.get(operation.id)?.graph_device_operation_count ?? 0,
                inputShapes: operation.inputs.map((tensor) => toReadableShape(tensor.shape)),
                // Parsed here rather than forwarded raw: only this one field is needed
                // downstream, and the arguments it comes from are 444-678 KiB per report.
                fusedActivation: fusedActivationOf(operation.arguments),
                durationSeconds: operation.duration,
                memoryDeltaBytes: tensorBytes(operation.outputs) - tensorBytes(operation.inputs),
            })),
        [operationList, summaryById],
    );

    const operationById = useMemo(() => {
        const byId = new Map<number, OperationRecord>();
        for (const operation of operationList) {
            byId.set(operation.id, operation);
        }
        return byId;
    }, [operationList]);

    // Memoised because `isBlockExpanded` is called once per block from a memo and twice
    // more per block from the render body: a `.some()` there made three O(B²) walks, two
    // of them on every filter keystroke and drag frame. #1980
    const detectedBlockIds = useMemo(() => new Set(detectedBlocks.map((block) => block.instanceId)), [detectedBlocks]);

    const isBlockExpanded = useCallback(
        (instanceId: string) => {
            // Two opposite defaults: a grouping block is unrolled unless folded (#1977),
            // a weight fan is folded unless unrolled, because its switch is already on.
            // Told apart by membership of `detectedBlocks` — fans are not in it — rather
            // than by sniffing the id, which would break for the next detector added.
            if (!detectedBlockIds.has(instanceId)) {
                const members = weightFanMembersOf(instanceId);
                if (members === null || expandedBlockIds === null) {
                    return expandedBlockIds?.has(instanceId) ?? false;
                }
                // Containment, not equality, because the builder decides the same
                // question that way: a grouping fold merges or splits a fan and the
                // id changes, so the decision the reader made is remembered under a
                // name the fan no longer has. Asking by equality made the fold pill
                // on a merged fan compute the wrong direction. #2028
                //
                // Only fan ids take this branch, and only from the click path and the
                // panel lookup — the callers that walk `detectedBlocks` all pass ids
                // that are in it and leave above. Called per node from a render pass
                // it would be blocks x remembered ids of decoding per frame.
                return expandedBlockIds.has(instanceId) || fanIdsCovering(expandedBlockIds, members).length > 0;
            }
            return expandedBlockIds === null || expandedBlockIds.has(instanceId);
        },
        [expandedBlockIds, detectedBlockIds],
    );

    // Out of the render body: these were two more per-block walks evaluated on every
    // render, including drag frames. #1980
    const areAllBlocksExpanded = useMemo(
        () => detectedBlocks.length > 0 && detectedBlocks.every((block) => isBlockExpanded(block.instanceId)),
        [detectedBlocks, isBlockExpanded],
    );

    const areAllBlocksCollapsed = useMemo(
        () => detectedBlocks.length === 0 || detectedBlocks.every((block) => !isBlockExpanded(block.instanceId)),
        [detectedBlocks, isBlockExpanded],
    );

    const collapsedMemberIds = useMemo(() => {
        const memberIds = new Set<number>();
        for (const block of detectedBlocks) {
            if (!isBlockExpanded(block.instanceId)) {
                for (const memberOpId of block.operationIds) {
                    memberIds.add(memberOpId);
                }
            }
        }
        return memberIds;
    }, [detectedBlocks, isBlockExpanded]);

    // "Which block owns this op?" was four separate linear scans, two of them inside
    // per-render memos. Instances are disjoint, and first-wins matches the `find`
    // these replace.
    const blockByMemberOperationId = useMemo(() => {
        const byOperationId = new Map<number, OpGraphBlockSummary>();
        for (const block of detectedBlocks) {
            for (const memberOpId of block.operationIds) {
                if (!byOperationId.has(memberOpId)) {
                    byOperationId.set(memberOpId, block);
                }
            }
        }
        return byOperationId;
    }, [detectedBlocks]);

    // Kept apart from the grouping map rather than merged into it. An operation can be
    // named by both — a grouping block lists it whether or not that block is folded,
    // and a fan forms from operations no *folded* block has claimed — so one map with
    // one winner answers with whichever was inserted first, which on an unrolled
    // grouping block is the owner that is not drawing anything. #2028
    const fanByMemberOperationId = useMemo(() => {
        const byOperationId = new Map<number, OpGraphBlockSummary>();
        for (const fan of weightFans) {
            for (const memberOpId of fan.operationIds) {
                if (!byOperationId.has(memberOpId)) {
                    byOperationId.set(memberOpId, fan);
                }
            }
        }
        return byOperationId;
    }, [weightFans]);

    // Innermost first. A fan's members are drawn inside its container, and that
    // container can sit inside a grouping block's span, so when both name an
    // operation the fan is the nearer owner. Ordered once here because the two
    // readers below both need the order and disagree about which end: a double-click
    // folds the innermost *open* owner, and taking whichever map answered first folded
    // the layer block instead of the fan drawn around the node the reader clicked. The
    // panel takes the other end -- see `selectedBlock`. #2028
    const ownersOf = useCallback(
        (memberId: number): OpGraphBlockSummary[] =>
            [fanByMemberOperationId.get(memberId), blockByMemberOperationId.get(memberId)].filter(
                (owner): owner is OpGraphBlockSummary => owner !== undefined,
            ),
        [fanByMemberOperationId, blockByMemberOperationId],
    );

    // The owner to unroll for an op with no node of its own: the outermost folded one. Just after a
    // fold, before the rebuild lands, an op still reads as folded into a fan and the block around it. #2086
    const foldedOwnerToOpen = useCallback(
        (memberId: number): OpGraphBlockSummary | null =>
            ownersOf(memberId)
                .filter((owner) => !isBlockExpanded(owner.instanceId))
                .at(-1) ?? null,
        [ownersOf, isBlockExpanded],
    );

    // An expanded operation's frames come with its detail, fetched when it is first
    // expanded and shared with Operation Details' cache: the operations the graph
    // draws carry no captured graph. #2460
    const queryClient = useQueryClient();
    // What the detail query reads of the report, rather than the atom's object: a
    // rebuilt-but-equivalent report would otherwise rebuild every expanded query. #2460
    const profilerSyncedName = activeProfilerReport?.syncedName;
    const detailReport = useMemo(
        () => (profilerReportPath === null ? null : { path: profilerReportPath, syncedName: profilerSyncedName }),
        [profilerReportPath, profilerSyncedName],
    );
    // In query order, so each query's id is read by its index rather than out of its key.
    const expandedIdList = useMemo(() => [...expandedOperationIds], [expandedOperationIds]);
    const expandedDetailQueries = useMemo(
        () => expandedIdList.map((id) => operationDetailQueryOptions(id, detailReport)),
        [expandedIdList, detailReport],
    );
    const { detailsById, states: detailStates } = useQueries({
        queries: expandedDetailQueries,
        combine: combineExpandedDetails,
    });
    const [loadingOperationIds, failedOperationIds] = useMemo(() => {
        const loading = new Set<number>();
        const failed: number[] = [];
        expandedIdList.forEach((id, index) => {
            if (detailStates[index] === ExpandedDetailState.LOADING) {
                loading.add(id);
            } else if (detailStates[index] === ExpandedDetailState.FAILED) {
                failed.push(id);
            }
        });
        return [loading.size === 0 ? NO_LOADING_OPERATION_IDS : (loading as ReadonlySet<number>), failed];
    }, [expandedIdList, detailStates]);

    // A detail that could not be read leaves its operation drawn collapsed, and the anchor it
    // armed is dropped rather than spent on a later, unrelated rebuild. The operation stays in
    // the expanded set, so its next click retries the fetch instead of collapsing it.
    // Each failure is reported once: the list is rebuilt whenever any expanded detail changes.
    const reportedFailuresRef = useRef<ReadonlySet<number>>(new Set());
    useEffect(() => {
        const newlyFailed = failedOperationIds.filter((id) => !reportedFailuresRef.current.has(id));
        reportedFailuresRef.current = new Set(failedOperationIds);
        if (newlyFailed.length === 0) {
            return;
        }
        const anchor = pendingViewportAnchorRef.current;
        if (anchor !== null && newlyFailed.includes(getAnchoredOperationId(anchor))) {
            dropPendingViewportIntent();
        }
        createToast(getDetailFailureMessage(newlyFailed), undefined, ToastType.ERROR);
    }, [failedOperationIds, dropPendingViewportIntent]);

    // Only the expanded operations are assembled: one operation's frame stream
    // runs to thousands of nodes, so deriving all of them up front would pay for
    // the ones nobody opens. Built from the details that have arrived rather than
    // the expanded ids, so an expand still waiting on its detail leaves this array
    // as it was and no build runs. The order is the builder's to ignore: it keys them by id.
    const deviceSubgraphs = useMemo<OpGraphDeviceSubgraph[]>(() => {
        const assembled: OpGraphDeviceSubgraph[] = [];
        for (const detail of Object.values(detailsById)) {
            // An operation outside the list, as a narrowed range leaves one, draws nothing.
            if (operationById.has(detail.id) && !collapsedMemberIds.has(detail.id)) {
                let subgraph = deviceSubgraphCache.get(detail.id);
                if (subgraph === undefined) {
                    subgraph = buildDeviceOperationSubgraphFromDetail(detail);
                    deviceSubgraphCache.set(detail.id, subgraph);
                }
                if (subgraph) {
                    assembled.push(subgraph);
                }
            }
        }
        return assembled.length === 0 ? NO_DEVICE_SUBGRAPHS : assembled;
    }, [detailsById, collapsedMemberIds, operationById, deviceSubgraphCache]);

    // React Flow reports selection by node id; the panel and the toolbar work in
    // operation ids.
    const operationIdByNodeId = useMemo(() => {
        const idsByNodeId = new Map<string, number>();
        for (const entry of nodeIndex) {
            idsByNodeId.set(entry.id, entry.operationId);
        }
        return idsByNodeId;
    }, [nodeIndex]);

    const positionByOperationId = useMemo(() => buildPositionByOperationId(nodeIndex), [nodeIndex]);

    const operationNamesById = useMemo(() => {
        const namesById = new Map<number, string>();
        for (const operation of operationList) {
            namesById.set(operation.id, operation.name);
        }
        return namesById;
    }, [operationList]);
    // The latest names, for `onBuilt` to take: a reply it accepts is for the latest source, since
    // stale ones are dropped by request id.
    const operationNamesByIdRef = useRef(operationNamesById);
    useEffect(() => {
        operationNamesByIdRef.current = operationNamesById;
    }, [operationNamesById]);
    // The names the graph on screen was built from, so a range narrowed mid-build doesn't blank
    // the rows of ops the graph has yet to drop. #2088
    const [drawnOperationNamesById, setDrawnOperationNamesById] = useState(operationNamesById);

    const onBuilt = useCallback(
        (graph: OpGraphBuiltGraph) => {
            const edgesForBuild = graph.edges.map((edge) => ({ ...edge, markerEnd: EDGE_MARKER }));
            setNodes(graph.nodes);
            setEdges(edgesForBuild);
            setBuiltEdges(edgesForBuild);
            // Device operations are deliberately absent: the index is what the perf
            // ramp, the critical path DAG, the filter and prev/next are computed
            // over, and a child has no duration, no name worth matching and no
            // place in the operation sequence. Leaving them out is what keeps them
            // from being scored as zero-cost operations. #1195
            const indexEntries: OpGraphNodeIndexEntry[] = [];
            const renderedByOpId = new Map<number, string>();
            // A weight-fan container joins device operations in being left out. It is
            // chrome around nodes that are themselves indexed, and its `operationId` is
            // its first member's -- so indexing it put a second entry under that id and
            // `buildPositionByOperationId` is first-wins, which parked the member's
            // prev/next cursor on the container. Next from the member then named the
            // member. Removing `memberOperationIds` was not enough on its own. #2028
            for (const node of graph.nodes) {
                if (node.type !== OpGraphNodeType.DEVICE_OP && node.type !== OpGraphNodeType.WEIGHT_GROUP) {
                    indexEntries.push({
                        id: node.id,
                        operationId: node.data.operationId,
                        name: node.data.filterString,
                        memberNames: node.data.memberNames,
                        memberOperationIds: node.data.memberOperationIds,
                    });
                    if (node.data.memberOperationIds !== undefined) {
                        for (const memberId of node.data.memberOperationIds) {
                            renderedByOpId.set(memberId, node.id);
                        }
                    } else {
                        renderedByOpId.set(node.data.operationId, node.id);
                    }
                }
            }
            // Sorted rather than taken in array order. The comment above calls this
            // the operation sequence, and it was one only by accident of the builder
            // emitting top-level nodes in that order -- fan members are emitted last,
            // because React Flow needs a parent ahead of its children, so stepping
            // back from one jumped to the end of the graph. Sorting states the
            // property the index is read for instead of inheriting it. #2028
            indexEntries.sort((left, right) => left.operationId - right.operationId);
            setNodeIndex(indexEntries);
            setNodeIdByOperationId(renderedByOpId);
            setDrawnOperationNamesById(operationNamesByIdRef.current);
            // A new array with the same detections rebuilds `deviceSubgraphs`, and
            // `runBuild` then loops.
            pendingEmptyPaneCheckRef.current = true;
            const nextBlocks = graph.blocks && graph.blocks.length > 0 ? graph.blocks : NO_BLOCKS;
            const nextFans = graph.weightFans && graph.weightFans.length > 0 ? graph.weightFans : NO_BLOCKS;
            // Same identity preservation as `detectedBlocks` below: a fresh array on
            // every delivered build would churn `fanByMemberOperationId` and the two
            // selectors reading it, on builds that changed nothing about fans.
            setWeightFans((previous) => (areSameBlockSummaries(previous, nextFans) ? previous : nextFans));
            // "Collapse all" is `[]`, which names no instance and so cannot go stale.
            // "Expand all" is a list of ids, and that asymmetry is a bug: a rebuild
            // that renames an instance -- a deallocate first in a repeating unit, or
            // one right after a layer delimiter, both change a span's first member --
            // makes every held id miss, and a miss reads as folded. So Expand all
            // flipped to Collapse all, the mirror of #2015. Carried forward as the intent
            // it was rather than as the ids it happened to be. #2015
            setExpandedBlockIds((previous) => carryUnrollAll(previous, detectedBlocksRef.current, nextBlocks));
            setDetectedBlocks((previous) => (areSameBlockSummaries(previous, nextBlocks) ? previous : nextBlocks));

            // An op can drop out between builds (isolated, or filtered as a
            // deallocate). Clear rather than fall back: a selection is only ever what
            // the user clicked or the URL named, so inventing one is wrong. #2007
            const desired = selectedOperationIdRef.current;
            const isPresent = desired !== null && nodeHoldingOperation(graph.nodes, desired) !== undefined;
            if (desired !== null && !isPresent) {
                setSelectedOperationId(null);
            }
            // Deferred to `nodes`: no layout exists on the mount that reads `operationId`.
            // An expand or collapse has an anchor waiting that would otherwise fight it.
            // The anchor guard ignores an anchor left over from another report: the node
            // effect below discards those without triggering a build, so letting one block
            // the frame leaves the new report at the old report's viewport.
            const anchor = pendingViewportAnchorRef.current;
            const hasLiveAnchor = anchor !== null && isSameReportScope(anchor.reportScope, reportScope);
            if (framedProfilerPathRef.current !== profilerReportPath && !hasLiveAnchor) {
                // Keyed on what the build actually rendered, not on the selection's
                // presence above: the two diverge as soon as the user clicks a node.
                const entryTarget =
                    operationId !== undefined && renderedByOpId.has(operationId)
                        ? operationId
                        : (graph.nodes[0]?.data.operationId ?? null);
                if (entryTarget !== null) {
                    pendingEntryFrameRef.current = entryTarget;
                }
            }
        },
        [setNodes, setEdges, operationId, profilerReportPath, reportScope],
    );

    const { runBuild, isBuilding } = useOpGraphLayoutWorker(sourceOperations, onBuilt);

    // The only inputs that change the node set or the layout geometry, and so the
    // only ones that may trigger a rebuild.
    const buildOptions = useMemo<OpGraphBuildOptions>(
        () => ({
            hideDeallocate,
            deviceSubgraphs,
            expandedBlockIds: foldDecisionToOption(expandedBlockIds),
            grouping,
            collapseWeightLoads,
        }),
        [hideDeallocate, deviceSubgraphs, expandedBlockIds, grouping, collapseWeightLoads],
    );

    // `sourceOperations` isn't read here — it's the signal that the worker holds a
    // new report and the current build is stale.
    useEffect(() => {
        runBuild(buildOptions);
    }, [runBuild, sourceOperations, buildOptions]);

    // The toolbar floats over the pane, so the band it covers is unusable for both
    // movers below. Measured from its bottom edge rather than its height: it sits at
    // `top: 12px`, and its rows wrap with the window's width.
    const paneChromeInset = useCallback((pane: DOMRect): number => {
        const toolbar = containerRef.current?.querySelector('.op-graph-toolbar')?.getBoundingClientRect();
        return toolbar === undefined ? 0 : Math.max(0, toolbar.bottom - pane.top);
    }, []);

    // The side column floats over the pane's right edge the same way, so a node the list locates must not
    // land behind it. Its class says whether it spans the pane.
    const paneSideInset = useCallback((pane: DOMRect): Readonly<PaneSideInset> => {
        const side = containerRef.current?.querySelector(`.${SIDE_CLASS}`);
        if (!side) {
            return NO_SIDE_INSET;
        }
        const rect = side.getBoundingClientRect();
        return {
            width: Math.max(0, pane.right - rect.left),
            bottom: side.classList.contains(SIDE_STRETCHED_CLASS) ? pane.height : Math.max(0, rect.bottom - pane.top),
        };
    }, []);

    // One place reads both insets, so every reveal keeps clear of the same chrome.
    const shiftedToReveal = useCallback(
        (bounds: GraphBounds, viewport: Viewport, pane: DOMRect): Viewport => {
            const { dx, dy } = revealPanShift(bounds, viewport, pane, paneChromeInset(pane), paneSideInset(pane));
            return { ...viewport, x: viewport.x + dx, y: viewport.y + dy };
        },
        [paneChromeInset, paneSideInset],
    );

    // Pans, never zooms, and does nothing when the target is already on screen: the
    // viewport is the user's place in the graph, and only they may change its scale.
    const panIntoView = useCallback(
        (bounds: GraphBounds | null) => {
            const pane = containerRef.current?.getBoundingClientRect();
            if (bounds === null || pane === undefined) {
                return;
            }
            const viewport = getViewport();
            const shifted = shiftedToReveal(bounds, viewport, pane);
            if (shifted.x === viewport.x && shifted.y === viewport.y) {
                return;
            }
            void setViewport(shifted, { duration: FOCUS_DURATION_MS });
        },
        [getViewport, setViewport, shiftedToReveal],
    );

    // `getInternalNode` rather than `getNode`: a node inside a container carries a
    // parent-relative `position`, and panning to that lands near the graph origin
    // instead of on the node. The store already holds the resolved coordinate. #2028
    const pannableNodeAt = useCallback(
        (nodeId: string) => {
            const internal = getInternalNode(nodeId);
            return internal === undefined ? undefined : { ...internal, position: internal.internals.positionAbsolute };
        },
        [getInternalNode],
    );

    const focusOperation = useCallback(
        (id: number) => {
            const node = pannableNodeAt(nodeIdByOperationId.get(id) ?? String(id));
            panIntoView(node === undefined ? null : boundsOfNodes([node]));
        },
        [pannableNodeAt, nodeIdByOperationId, panIntoView],
    );

    // What the panel's Recenter and the toolbar's Center buttons do, and the one mover
    // that acts on an already-visible target. `panIntoView` is minimal by design and
    // returns no shift once the node fits, so routing them through it made each do
    // nothing in exactly the case it is pressed: while reading that node's panel.
    const centerOperation = useCallback(
        (id: number) => {
            const node = pannableNodeAt(nodeIdByOperationId.get(id) ?? String(id));
            const pane = containerRef.current?.getBoundingClientRect();
            const bounds = node === undefined ? null : boundsOfNodes([node]);
            if (bounds === null || pane === undefined) {
                return;
            }
            const viewport = getViewport();
            const { dx, dy } = centerPanShift(bounds, viewport, pane, paneChromeInset(pane), paneSideInset(pane));
            void setViewport({ ...viewport, x: viewport.x + dx, y: viewport.y + dy }, { duration: FOCUS_DURATION_MS });
        },
        [pannableNodeAt, nodeIdByOperationId, getViewport, setViewport, paneChromeInset, paneSideInset],
    );

    // The only place a zoom is chosen for the user. Reads the committed array, not
    // `getNode`, which trails `setNodes` and on entry silently framed nothing.
    const frameOnEntry = useCallback(
        (allNodes: readonly OpGraphFlowNode[], startId: number): boolean => {
            // Container children carry parent-relative positions, so the graph box
            // and the start node both need resolving before they mean anything. #2028
            const at = absolutePositionsOf(allNodes);
            const graph = boundsOfNodes(allNodes, at);
            const startNode = nodeHoldingOperation(allNodes, startId);
            const pane = containerRef.current?.getBoundingClientRect();
            // A zero-size pane (mounted inside a collapsed or transitioning panel) would
            // clamp to the overview floor and latch the report there with no retry.
            if (graph === null || pane === undefined || pane.width === 0 || pane.height === 0) {
                return false;
            }
            const start = startNode === undefined ? graph : (boundsOfNodes([startNode], at) ?? graph);
            const framed = entryViewport(graph, start, pane, paneChromeInset(pane));
            // A graph that fits is framed whole, which can leave the op the URL names under the details opening with it.
            const target =
                startNode === undefined || startId !== operationId ? framed : shiftedToReveal(start, framed, pane);
            void setViewport(target, { duration: FOCUS_DURATION_MS });
            return true;
        },
        [setViewport, paneChromeInset, shiftedToReveal, operationId],
    );

    useEffect(() => {
        const target = pendingEntryFrameRef.current;
        if (target === null || nodes.length === 0 || !frameOnEntry(nodes, target)) {
            return;
        }
        pendingEntryFrameRef.current = null;
        justFramedRef.current = true;
        framedProfilerPathRef.current = profilerReportPath;
        // The frame already put the named op in view, so the effect below must not
        // pan to it as well — the pan reads the pre-tween viewport and would undo
        // the zoom the frame just chose.
        focusedUrlOperationRef.current = operationId ?? null;
    }, [nodes, frameOnEntry, profilerReportPath, operationId]);

    // A rebuild that replaces the node set rather than re-laying it out — narrowing the
    // operation range — lays the new graph out from the origin while the reader is
    // panned elsewhere, leaving an empty pane. Pan, never zoom, and only when the
    // alternative is showing nothing. #2008
    useEffect(() => {
        const pane = containerRef.current?.getBoundingClientRect();
        // Both read and cleared first. `isRebuildCommit` keeps a measurement commit
        // out entirely; `justFramed` covers the rebuild commit the entry frame
        // already handled, where `getViewport` is still pre-tween — the same fact
        // the URL pan above defers to — so panning from it would write the old zoom
        // back over the one the frame just chose.
        const isRebuildCommit = pendingEmptyPaneCheckRef.current;
        pendingEmptyPaneCheckRef.current = false;
        const justFramed = justFramedRef.current;
        justFramedRef.current = false;
        if (
            !isRebuildCommit ||
            justFramed ||
            pane === undefined ||
            pendingEntryFrameRef.current !== null ||
            pendingViewportAnchorRef.current !== null ||
            pendingRevealRef.current !== null
        ) {
            return;
        }
        // Measured below the bail rather than above it. This effect runs on every
        // commit, including each drag frame -- `styledNodes` hands back a fresh array
        // — and resolving the container chain is two maps and an object per node over
        // a set that reaches into the thousands once a device subgraph is expanded.
        // Only a rebuild commit gets that far. #2028
        const bounds = boundsOfNodes(nodes, absolutePositionsOf(nodes));
        if (bounds === null || intersectsPane(bounds, getViewport(), pane)) {
            return;
        }
        panIntoView(bounds);
    }, [nodes, getViewport, panIntoView]);

    // Read by the effect below, which must not rerun when an expand's detail lands: the
    // graph that draws it has not been built yet.
    const loadingOperationIdsRef = useRef<ReadonlySet<number>>(loadingOperationIds);
    useEffect(() => {
        loadingOperationIdsRef.current = loadingOperationIds;
    }, [loadingOperationIds]);
    // Read by `toggleOperationExpansion` rather than listed in its dependencies: the array is
    // rebuilt whenever any expanded detail changes, and the toggle reaches every expander
    // through context, so depending on it re-rendered all of them on each expand. #2460
    const failedOperationIdsRef = useRef<readonly number[]>(failedOperationIds);
    useEffect(() => {
        failedOperationIdsRef.current = failedOperationIds;
    }, [failedOperationIds]);

    // Read from the committed array rather than `getNode`, which trails `setNodes`
    // by a tick and would translate against the pre-rebuild position.
    useEffect(() => {
        const anchor = pendingViewportAnchorRef.current;
        const reveal = pendingRevealRef.current;
        if (anchor === null && reveal === null) {
            return;
        }
        const staleScope =
            (anchor !== null && !isSameReportScope(anchor.reportScope, reportScope)) ||
            (reveal !== null && !isSameReportScope(reveal.reportScope, reportScope));
        if (nodes.length === 0 || staleScope) {
            dropPendingViewportIntent();
            if (staleScope) {
                setRevealedNodeIds(null);
            }
            return;
        }
        // An expand still waiting on its detail keeps both for the build that draws it,
        // rather than spending them on a rebuild something else asked for meanwhile. #2460
        if (anchor !== null && loadingOperationIdsRef.current.has(getAnchoredOperationId(anchor))) {
            return;
        }
        dropPendingViewportIntent();

        let viewport = getViewport();
        // Resolved rather than read off the node: `armViewportAnchor` recorded the
        // pane point through `pannableNodeAt`, which is absolute, so a container
        // child's parent-relative `position` here would translate by the container's
        // own offset. Reachable by expanding the device subgraph of an operation that
        // is a member of an unrolled fan. #2028
        const positions = anchor === null ? null : absolutePositionsOf(nodes);
        if (anchor !== null && positions !== null) {
            const anchored =
                nodes.find((node) => node.id === anchor.nodeId) ??
                nodes.find((node) => node.id === anchor.fallbackNodeId);
            const at = anchored === undefined ? undefined : (positions.get(anchored.id) ?? anchored.position);
            if (at !== undefined) {
                viewport = {
                    zoom: viewport.zoom,
                    x: anchor.paneX - at.x * viewport.zoom,
                    y: anchor.paneY - at.y * viewport.zoom,
                };
            }
            if (anchor.takesFocus) {
                // A block's first member can open into a fan that only forms once the block is open.
                const fallbackOperationId = Number(anchor.fallbackNodeId);
                const focusTarget =
                    anchored ??
                    (Number.isInteger(fallbackOperationId)
                        ? nodeHoldingOperation(nodes, fallbackOperationId)
                        : undefined);
                if (focusTarget !== undefined) {
                    const { id } = focusTarget;
                    // React Flow renders the rebuilt nodes a pass after this commit.
                    requestAnimationFrame(() => focusToggledNode(containerRef.current, id, id === anchor.nodeId));
                }
            }
        }

        if (reveal !== null) {
            // The anchor pins one node; the rest of the revealed set can still land
            // outside the pane, which is the "I opened one and can't see it" half of
            // the report. Pan by the minimum that brings the whole set in. #1944
            const revealed = nodes.filter((node) => reveal.nodeIds.has(node.id));
            const pane = containerRef.current?.getBoundingClientRect();
            if (revealed.length > 0 && pane !== undefined) {
                // Unrolling a fan reveals its members, which are container children.
                const bounds = boundsOfNodes(revealed, positions ?? absolutePositionsOf(nodes));
                if (bounds !== null) {
                    viewport = shiftedToReveal(bounds, viewport, pane);
                }
            }

            // No timer: the ring pulses for attention and then rests faint, and the
            // faint state is worth keeping — it is the answer to "which ones did I
            // just open", which stays useful for as long as they are open. The next
            // toggle replaces the set, so only one group is ever marked.
            setRevealedNodeIds(reveal.nodeIds);
        }

        void setViewport(viewport, { duration: FOCUS_DURATION_MS });
    }, [nodes, reportScope, getViewport, setViewport, shiftedToReveal, dropPendingViewportIntent]);

    const armViewportAnchor = useCallback(
        (nodeId: string, fallbackNodeId: string, takesFocus: boolean) => {
            const node = pannableNodeAt(nodeId) ?? pannableNodeAt(fallbackNodeId);
            if (!node) {
                return;
            }
            const { x, y, zoom } = getViewport();
            pendingViewportAnchorRef.current = {
                nodeId,
                fallbackNodeId,
                paneX: node.position.x * zoom + x,
                paneY: node.position.y * zoom + y,
                reportScope,
                takesFocus,
            };
        },
        [pannableNodeAt, getViewport, reportScope],
    );

    const toggleOperationExpansion = useCallback(
        (targetOperationId: number, { fromKeyboard = false }: OpGraphToggleOptions = {}) => {
            const nodeId = String(targetOperationId);
            // An op node is its own fallback: unlike a block toggle, the anchor id
            // does not flip to a member.
            armViewportAnchor(nodeId, nodeId, fromKeyboard);
            // Both directions, and a retry: folding shrinks the node back and is just as easy
            // to lose track of as expanding.
            pendingRevealRef.current = { nodeIds: new Set([nodeId]), reportScope };
            // Drawn collapsed after its detail failed, so a click is a retry, not a collapse.
            if (failedOperationIdsRef.current.includes(targetOperationId)) {
                void queryClient.refetchQueries({
                    queryKey: operationDetailQueryOptions(targetOperationId, detailReport).queryKey,
                    exact: true,
                });
                return;
            }
            setExpandedOperationIds((previous) => {
                const next = new Set(previous);
                // A failed delete means it wasn't expanded, so this is the expand.
                if (!next.delete(targetOperationId)) {
                    next.add(targetOperationId);
                }
                return next;
            });
        },
        [armViewportAnchor, reportScope, queryClient, detailReport],
    );

    const toggleBlockExpansion = useCallback(
        (instanceId: string, { revealOperationId, fromKeyboard = false }: OpGraphBlockToggleOptions = {}) => {
            // Both lists, because both reach this handler: the toolbar and a grouping
            // block's pill name a `detectedBlocks` entry, and a fan's container pill
            // and a double-click on a member name a fan. Looking in one of them left
            // `block` undefined for every fan, which cost three things below -- the
            // anchor fell back to the container id, unrolling revealed the container
            // rather than the members it produces, and folding skipped the device-op
            // cleanup, stranding a member's subgraph in `expandedOperationIds` where
            // nothing draws it and every later build still ships it to the worker.
            // Newly reachable here: before #2028 an unrolled fan could not be folded.
            const block =
                detectedBlocks.find((entry) => entry.instanceId === instanceId) ??
                weightFans.find((entry) => entry.instanceId === instanceId);
            const firstOpId = block?.operationIds[0];
            armViewportAnchor(instanceId, firstOpId === undefined ? instanceId : String(firstOpId), fromKeyboard);
            // Highlight what this toggle *produces*: the member operations when unrolling,
            // or only the op a caller unrolls toward, and the block itself when folding.
            // Folding needs it most — a double-click on a member replaces the very node the
            // user clicked, which is the "I'm going to click op 49, where has it gone" report. #1944
            const isUnrolling = !isBlockExpanded(instanceId);
            let revealedIds = [instanceId];
            let revealedFanId: string | null = null;
            if (isUnrolling && revealOperationId !== undefined) {
                revealedIds = [String(revealOperationId)];
                // A folded block keeps its members out of fan detection, so the op's
                // fan forms only after this unroll; a one-op decision opens it. #2086
                if (collapseWeightLoads && detectedBlockIds.has(instanceId)) {
                    revealedFanId = fanIdOf([revealOperationId]);
                }
            } else if (isUnrolling && block !== undefined) {
                revealedIds = block.operationIds.map((memberId) => String(memberId));
            }
            pendingRevealRef.current = { nodeIds: new Set(revealedIds), reportScope };
            // Siblings rather than nested: a state updater must be pure, and
            // `isUnrolling` already decides the branch outside it.
            setExpandedBlockIds((previous) => {
                if (isUnrolling) {
                    return withOwnerUnrolled(
                        previous,
                        detectedBlocks,
                        instanceId,
                        revealedFanId === null ? [] : [revealedFanId],
                    );
                }
                // `null` means every instance is unrolled, so folding one has to
                // materialise the others as expanded first: `new Set(null)` is empty,
                // and deleting from that would fold the whole graph. #1977
                const next = new Set(previous ?? detectedBlocks.map((entry) => entry.instanceId));
                next.delete(instanceId);
                // Deleting the id alone is not enough for a fan. The builder treats any
                // remembered id whose membership covers these operations as "the reader
                // opened this", so a decision recorded under the fan's pre-merge name
                // survives the delete and re-opens it on the next build — the fan then
                // never folds, however many times it is clicked. Both routes into this
                // handler reach a fan now: the container's own pill, and a double-click
                // on a member. #1988, #2028
                const foldedFanMembers = weightFanMembersOf(instanceId);
                if (foldedFanMembers !== null) {
                    const covering = fanIdsCovering(next, foldedFanMembers);
                    // A covering id can be holding more than this fan open. The
                    // reader unrolls a merged fan, a grouping unroll splits it back
                    // into the two it was made of, and one remembered superset is now
                    // the only thing keeping either open -- so dropping it to fold one
                    // folded the other too, which is the graph-wide reset this whole
                    // change exists to stop. Each sibling is re-recorded under the name
                    // it has now, before the shared one goes. #2028
                    for (const fan of weightFans) {
                        if (fan.instanceId !== instanceId && fanIdsCovering(covering, fan.operationIds).length > 0) {
                            next.add(fan.instanceId);
                        }
                    }
                    for (const remembered of covering) {
                        next.delete(remembered);
                    }
                }
                return next;
            });
            if (!isUnrolling && block !== undefined) {
                setExpandedOperationIds((previous) => withoutBlockMembers(previous, [block]));
            }
        },
        [
            armViewportAnchor,
            detectedBlocks,
            detectedBlockIds,
            weightFans,
            isBlockExpanded,
            collapseWeightLoads,
            reportScope,
        ],
    );

    const expandAllBlocks = useCallback(() => {
        // Unions rather than replaces: the set also holds weight-fan ids, which this
        // button does not own. Replacing it silently re-folded a fan the user had
        // opened, and `areAllBlocksExpanded` then read true and disabled the button —
        // leaving no route back to a fully unrolled graph. #1980
        setExpandedBlockIds(
            (previous) => new Set([...(previous ?? []), ...detectedBlocks.map((block) => block.instanceId)]),
        );
    }, [detectedBlocks]);

    const collapseAllBlocks = useCallback(() => {
        setExpandedBlockIds((previous) => withoutGroupingBlocks(previous, detectedBlockIds));
        setExpandedOperationIds((previous) => withoutBlockMembers(previous, detectedBlocks));
    }, [detectedBlocks, detectedBlockIds]);

    const handleGroupingChange = useCallback(
        (next: OpGraphGrouping) => {
            // Re-picking the mode already in use is not a second ask. Without this the
            // active button ran the fold below, so clicking it from the unrolled default
            // folded the graph — the Collapse button's job, and nobody else's.
            if (next === grouping) {
                return;
            }
            setGrouping(next);
            // Applied, not just armed. #1977 is about how a report *opens* — nobody
            // asked for a grouping then. Clicking one is the ask, so leaving the graph
            // unrolled made the control look broken: both modes rendered identically
            // and the difference only appeared after a separate Collapse. Dropping the
            // outgoing mode's ids folds whatever this mode detects and stops the set
            // naming blocks that no longer exist; weight-fan ids are not mode-specific,
            // so they stay. #1976
            setExpandedBlockIds((previous) => withoutGroupingBlocks(previous, detectedBlockIds));
            setExpandedOperationIds((previous) => withoutBlockMembers(previous, detectedBlocks));
            setRevealedNodeIds(null);
        },
        [grouping, detectedBlocks, detectedBlockIds],
    );

    // Nothing to reset: an id that survives this filter keeps its state, and
    // `carryUnrollAll` re-expresses the one decision whose ids are incidental.
    // #1977 dropped the whole decision here instead, which cost every reader their
    // collapse on an unrelated filter.
    //
    // This is the only control that can rename an instance. Detection is keyed on
    // `${sourceVersion}:${hideDeallocate}:${grouping}` in the layout worker, so
    // weight-load collapsing and device subgraphs never reach the detector at all
    // and cannot invalidate an id — which is why neither of those ever needed a
    // reset either. #2015
    const handleHideDeallocateChange = setHideDeallocate;

    // A URL naming an operation inside a folded owner has to open that owner, or the
    // link lands on a node the reader did not ask for and cannot see past. Both kinds
    // of owner: a fan buries an operation exactly as a grouping block does, and asking
    // only `detectedBlocks` meant a link into a folded fan showed the fan. Only folded
    // owners count, so a member of a folded fan inside an unrolled block opens the fan. #2028
    // Gated on a build having landed, because the latch below fires once: run before
    // the first graph arrives and it records the op as handled while there is nothing
    // to unroll it out of.
    if (
        operationId !== undefined &&
        revealedOperationId !== operationId &&
        (detectedBlocks.length > 0 || weightFans.length > 0)
    ) {
        setRevealedOperationId(operationId);
        // Unlike a slowest-operations row, this leaves the fan a weight load joins on
        // this unroll folded, so a link to one still lands on the fan. #2145
        const buried = foldedOwnerToOpen(operationId);
        if (buried !== null) {
            // A fan is folded by default, so this can run with `null` still in place. #2028
            setExpandedBlockIds((previous) => withOwnerUnrolled(previous, detectedBlocks, buried.instanceId));
        }
    }

    // Pan to the operation the URL names, once per named op. `focusOperation`'s
    // identity changes on every build (a fresh `nodeIdByOperationId`), so without the
    // latch every rebuild panned back to it against a stale layout.
    useEffect(() => {
        if (operationId === undefined) {
            // Leaving the latch set would make a return to the same op look handled.
            focusedUrlOperationRef.current = null;
            return;
        }
        if (focusedUrlOperationRef.current === operationId) {
            return;
        }
        focusedUrlOperationRef.current = operationId;
        focusOperation(operationId);
    }, [operationId, focusOperation]);

    const selectOperation = useCallback(
        (id: number) => {
            // An unchanged selection commits nothing to carry the pan, and its column is already in place.
            if (id === selectedOperationIdRef.current) {
                focusOperation(id);
                return;
            }
            pendingSelectionPanRef.current = id;
            setSelectedOperationId(id);
        },
        [focusOperation],
    );

    useEffect(() => {
        const id = pendingSelectionPanRef.current;
        pendingSelectionPanRef.current = null;
        // A selection cleared or replaced in the same batch leaves its pan behind.
        if (id !== null && id === selectedOperationId) {
            focusOperation(id);
        }
    }, [selectedOperationId, focusOperation]);

    // A row for an op inside a folded owner unrolls toward the op, so the row, the
    // details and the bar all describe its own node once the rebuild lands. #2086
    const selectListedOperation = useCallback(
        (id: number) => {
            const buried = foldedOwnerToOpen(id);
            const pendingReveal = pendingRevealRef.current;
            if (buried !== null) {
                toggleBlockExpansion(buried.instanceId, { revealOperationId: id });
            } else if (pendingReveal !== null) {
                // Whichever toggle armed this rebuild, the row is the reader's latest ask, so its op takes the reveal.
                pendingRevealRef.current = { ...pendingReveal, nodeIds: new Set([String(id)]) };
            } else {
                selectOperation(id);
                return;
            }
            // The rebuild's reveal pans to the op: panning now would aim at the layout being replaced.
            setSelectedOperationId(id);
        },
        [foldedOwnerToOpen, selectOperation, toggleBlockExpansion],
    );

    // Pressing Enter or Space on a focused node reaches React Flow's own handler,
    // which emits a select change and never calls `onNodeClick` — so a keyboard
    // user could move the selection ring without the panel, the highlight or the
    // prev/next cursor following. Reading selection here instead covers the
    // keyboard, the pointer and Escape through one path.
    const handleNodesChange = useCallback(
        (changes: NodeChange<OpGraphFlowNode>[]) => {
            let hasSelectChange = false;
            let selectedNodeId: string | null = null;
            for (const change of changes) {
                if (change.type === 'select') {
                    hasSelectChange = true;
                    if (change.selected) {
                        selectedNodeId = change.id;
                    }
                }
            }
            // A drag emits position changes only, so the common case forwards the
            // array it was handed rather than rebuilding it.
            if (!hasSelectChange) {
                onNodesChange(changes);
                return;
            }
            // Select changes are read and dropped rather than applied, leaving
            // `selectedOperationId` as the single answer to what is selected.
            const remainingChanges = changes.filter((change) => change.type !== 'select');
            if (remainingChanges.length > 0) {
                onNodesChange(remainingChanges);
            }
            if (selectedNodeId === null) {
                setSelectedOperationId(null);
                return;
            }
            const selectedId = operationIdByNodeId.get(selectedNodeId);
            // Pointer selection arrives here on mousedown and again as a click, and
            // re-running it would restart the centring tween mid-flight.
            if (selectedId !== undefined && selectedId !== selectedOperationIdRef.current) {
                selectOperation(selectedId);
            }
        },
        [onNodesChange, operationIdByNodeId, selectOperation],
    );

    // Clearing applies straight away so Escape and the clear button feel instant;
    // typed queries go through the debounce effect below.
    const handleQueryChange = useCallback((next: string) => {
        setFilterQuery(next);
        setCurrentMatchIndex(null);
        if (next === '') {
            setAppliedFilterQuery('');
        }
    }, []);

    // The same query matches a different set in the other mode, so the cursor
    // can't carry over.
    const handleModeChange = useCallback((next: GraphFilterMode) => {
        setFilterMode(next);
        setCurrentMatchIndex(null);
        sessionStorage.setItem(FILTER_MODE_STORAGE_KEY, next);
    }, []);

    useEffect(() => {
        if (filterQuery === '') {
            return undefined;
        }
        const timeoutId = window.setTimeout(() => setAppliedFilterQuery(filterQuery), FILTER_DEBOUNCE_MS);
        return () => window.clearTimeout(timeoutId);
    }, [filterQuery]);

    // Cmd/Ctrl+F focuses the filter while the graph is mounted; the native
    // find-in-page comes back as soon as the user navigates away.
    useEffect(() => {
        const handleFindShortcut = (event: KeyboardEvent) => {
            if (!(event.metaKey || event.ctrlKey) || event.key !== 'f' || event.shiftKey || event.altKey) {
                return;
            }
            event.preventDefault();
            filterRef.current?.focus();
        };
        window.addEventListener('keydown', handleFindShortcut);
        return () => {
            window.removeEventListener('keydown', handleFindShortcut);
        };
    }, []);

    const filterMatcher = useMemo(
        () => (appliedFilterQuery === '' ? null : buildGraphFilterMatcher(filterMode, appliedFilterQuery)),
        [filterMode, appliedFilterQuery],
    );

    const matches = useMemo<OpGraphMatches>(() => {
        if (!filterMatcher) {
            return EMPTY_MATCHES;
        }
        const ids = new Set<string>();
        const operationIdsInOrder: number[] = [];
        const buriedCountById = new Map<string, number>();
        let hiddenMatchCount = 0;
        for (const entry of nodeIndex) {
            if (filterMatcher.test(entry.name)) {
                ids.add(entry.id);
                operationIdsInOrder.push(entry.operationId);
            } else {
                let buried = 0;
                for (const memberName of entry.memberNames ?? []) {
                    if (filterMatcher.test(memberName)) {
                        buried += 1;
                    }
                }
                if (buried > 0) {
                    ids.add(entry.id);
                    operationIdsInOrder.push(entry.operationId);
                    buriedCountById.set(entry.id, buried);
                    hiddenMatchCount += buried;
                }
            }
        }
        return { ids, operationIdsInOrder, hiddenMatchCount, buriedCountById };
    }, [nodeIndex, filterMatcher]);

    // A query that matches nothing leaves the canvas alone rather than dimming
    // every node to 18%, which reads as a rendering fault.
    const matchedIds = matches.ids.size > 0 ? matches.ids : null;

    const { previousOperationId, nextOperationId } = useMemo(
        () => getAdjacentOperationIds(nodeIndex, selectedOperationId, positionByOperationId),
        [nodeIndex, selectedOperationId, positionByOperationId],
    );

    // Stepping matches only moves the viewport. Selection is the user's anchor —
    // and the reason a node stays lit while everything around it fades — so a
    // search walk shouldn't reassign it.
    const goToMatch = useCallback(
        (offset: number) => {
            const total = matches.operationIdsInOrder.length;
            if (total === 0) {
                return;
            }
            let nextIndex: number;
            if (currentMatchIndex === null) {
                nextIndex = offset > 0 ? 0 : total - 1;
            } else {
                nextIndex = (currentMatchIndex + offset + total) % total;
            }
            focusOperation(matches.operationIdsInOrder[nextIndex]);
            setCurrentMatchIndex(nextIndex);
        },
        [matches, currentMatchIndex, focusOperation],
    );

    const goToPreviousMatch = useCallback(() => goToMatch(-1), [goToMatch]);
    const goToNextMatch = useCallback(() => goToMatch(1), [goToMatch]);

    // Keyed by the operations an edge joins, not by its endpoints: an edge into an
    // expanded operation renders onto one of its device operations, and keying by
    // that would hide it from the operation's own neighbourhood.
    const { edgesBySource, edgesByTarget } = useMemo(() => {
        const bySource = new Map<string, OpGraphFlowEdge[]>();
        const byTarget = new Map<string, OpGraphFlowEdge[]>();
        for (const edge of edges) {
            const boundary = operationBoundaryOf(edge, nodeIdByOperationId);
            if (boundary !== null) {
                const outgoing = bySource.get(boundary.source);
                if (outgoing) {
                    outgoing.push(edge);
                } else {
                    bySource.set(boundary.source, [edge]);
                }
                const incoming = byTarget.get(boundary.target);
                if (incoming) {
                    incoming.push(edge);
                } else {
                    byTarget.set(boundary.target, [edge]);
                }
            }
        }
        return { edgesBySource: bySource, edgesByTarget: byTarget };
    }, [edges, nodeIdByOperationId]);

    const highlight = useMemo(() => {
        if (selectedOperationId === null) {
            return null;
        }
        const selectedId = operationNodeIdOf(selectedOperationId, nodeIdByOperationId) ?? String(selectedOperationId);
        const relationByNodeId = new Map<string, NodeRelation>();
        const relationByEdgeId = new Map<string, NodeRelation>();
        // Outputs first: a neighbour on both sides of a cycle reads as an input,
        // matching vis's precedence.
        // The neighbour is marked by its operation node, whether that renders
        // collapsed or as the group around an expanded subgraph.
        for (const edge of edgesBySource.get(selectedId) ?? []) {
            const targetId = operationNodeIdOf(targetOperationIdOf(edge), nodeIdByOperationId);
            if (targetId !== null) {
                relationByNodeId.set(targetId, NodeRelation.Output);
                relationByEdgeId.set(edge.id, NodeRelation.Output);
            }
        }
        for (const edge of edgesByTarget.get(selectedId) ?? []) {
            const sourceId = operationNodeIdOf(sourceOperationIdOf(edge), nodeIdByOperationId);
            if (sourceId !== null) {
                relationByNodeId.set(sourceId, NodeRelation.Input);
                relationByEdgeId.set(edge.id, NodeRelation.Input);
            }
        }
        return { selectedId, relationByNodeId, relationByEdgeId };
    }, [selectedOperationId, edgesBySource, edgesByTarget, nodeIdByOperationId]);

    const graphOperationIds = useMemo(() => {
        const ids: number[] = [];
        for (const entry of nodeIndex) {
            if (entry.memberOperationIds !== undefined) {
                ids.push(...entry.memberOperationIds);
            } else {
                ids.push(entry.operationId);
            }
        }
        return ids;
    }, [nodeIndex]);

    const perfOverlay = useMemo(
        () => buildOpGraphPerfOverlay(perfRows, isPerfReportLoaded, graphOperationIds),
        [perfRows, isPerfReportLoaded, graphOperationIds],
    );

    // Derived, so perf data arriving or going away can't leave a stored flag
    // disagreeing with what the encoding can show.
    const isPerfReady = perfOverlay.status === PerfOverlayStatus.READY;
    const isPerfOverlayActive = isPerfOverlayEnabled && isPerfReady;
    const isHotOpsActive = isHotOpsEnabled && isPerfReady;
    const isHotOpsMarkingActive = isHotOpsActive && hotOpsMarking !== null;
    const isCriticalPathActive = isCriticalPathEnabled && isPerfReady;

    // Zoom goes straight to the DOM: it changes every wheel frame, and through
    // state it would re-render the whole graph per frame to resize one bar, badge or path edge.
    // `OpGraphEdge` can afford `useStore` only because it selects a boolean.
    const isGraphZoomPublished = isPerfOverlayActive || isHotOpsMarkingActive || isCriticalPathActive;
    // Before paint, or the first frame divides by a missing or stale zoom.
    useLayoutEffect(() => {
        const container = containerRef.current;
        if (container === null || !isGraphZoomPublished) {
            return undefined;
        }
        let lastZoom: number | null = null;
        const writeZoom = (zoom: number) => {
            const quantised = getQuantisedGraphZoom(zoom);
            if (quantised !== lastZoom) {
                lastZoom = quantised;
                container.style.setProperty(GRAPH_ZOOM_VAR, String(quantised));
            }
        };
        writeZoom(flowStore.getState().transform[2]);
        // No selector support in the vanilla store, so every change calls back
        // and the guard above keeps it to one write per zoom bucket.
        return flowStore.subscribe((state) => writeZoom(state.transform[2]));
    }, [isGraphZoomPublished, flowStore]);

    // The path runs over operations, so an edge rendering into an expanded node has
    // to be presented as reaching the node: `findCriticalPath` drops edges whose
    // endpoints it has no node for, and the dependency would go missing. Edge ids
    // are preserved so the returned set still matches what is rendered.
    const topologyEdges = useMemo(() => {
        const topology: Array<{ id: string; source: string; target: string }> = [];
        for (const edge of builtEdges) {
            const boundary = operationBoundaryOf(edge, nodeIdByOperationId);
            if (boundary !== null) {
                topology.push({ id: edge.id, ...boundary });
            }
        }
        return topology;
    }, [builtEdges, nodeIdByOperationId]);

    const criticalPath = useMemo(() => {
        if (!isCriticalPathActive) {
            return EMPTY_CRITICAL_PATH;
        }
        const deviceTimeNsByOpId = new Map<number, number>();
        for (const [opId, aggregate] of perfOverlay.aggregatesByOpId) {
            deviceTimeNsByOpId.set(opId, aggregate.deviceTimeNs);
        }
        return findCriticalPath(nodeIndex, topologyEdges, deviceTimeNsByOpId);
    }, [isCriticalPathActive, perfOverlay, nodeIndex, topologyEdges]);

    useEffect(() => {
        if (criticalPath.hasCycle) {
            // Edges follow each tensor's consumer list, which nothing constrains
            // to run forwards, so a cycle is a property of the report rather than
            // a bug here. The annotation says the path is partial; this names the
            // reason for whoever is debugging the report.
            // eslint-disable-next-line no-console
            console.warn('operation graph critical path: cycle found, path covers the acyclic portion only');
        }
    }, [criticalPath]);

    // Null rather than an empty set so the styling passes below can keep their
    // early bail, and their memo identity, while the feature is off. Both keyed
    // on the node set: a single-node path has no edges, and dimming everything
    // around one outlined node is still the right read.
    const hasCriticalPath = criticalPath.nodeIds.size > 0;
    const criticalPathNodeIds = hasCriticalPath ? criticalPath.nodeIds : null;
    const criticalPathEdgeIds = hasCriticalPath ? criticalPath.edgeIds : null;

    // Built once per score change so the styling pass reuses these identities
    // instead of allocating one per node on every drag frame. The legend is the
    // key for these same bars, so its range comes out of the same pass rather than
    // a second walk of the whole node set — and neither runs with the overlay off,
    // when the legend is not rendered at all. #1944
    const renderedPerfStyling = useMemo(
        () => buildRenderedPerfStyling(perfOverlay, isPerfOverlayActive, nodeIndex),
        [isPerfOverlayActive, perfOverlay, nodeIndex],
    );
    const perfStyleByNodeId = renderedPerfStyling?.styleByNodeId ?? null;
    // The list's swatches key to the bars' range whether or not the bars are drawn.
    const perfRange = useMemo(
        () => renderedPerfStyling ?? (isHotOpsActive ? getRenderedPerfRange(perfOverlay, nodeIndex) : null),
        [renderedPerfStyling, isHotOpsActive, perfOverlay, nodeIndex],
    );
    const perfRangeMinNs = perfRange?.minNs ?? perfOverlay.minNs;
    const perfRangeMaxNs = perfRange?.maxNs ?? perfOverlay.maxNs;

    const hotOpRows = useMemo(
        () => (isHotOpsActive ? buildHotOpRows(perfOverlay, graphOperationIds, drawnOperationNamesById) : []),
        [isHotOpsActive, perfOverlay, graphOperationIds, drawnOperationNamesById],
    );
    // Resolved per node here rather than in the styling pass, which reruns on every drag frame.
    const hotRankByNodeId = useMemo(() => {
        if (!isHotOpsMarkingActive) {
            return null;
        }
        const ranks = buildHotRankByNodeId(getMarkedHotOpRanks(hotOpRows, hotOpsMarking), nodeIndex);
        // Empty is off too: `styledNodes` skips its pass only on null, and would map every node per drag frame.
        return ranks.size > 0 ? ranks : null;
    }, [isHotOpsMarkingActive, hotOpsMarking, hotOpRows, nodeIndex]);

    const styledNodes = useMemo(() => {
        if (
            !highlight &&
            !matchedIds &&
            !perfStyleByNodeId &&
            !criticalPathNodeIds &&
            !revealedNodeIds &&
            !hotRankByNodeId
        ) {
            return nodes;
        }
        return nodes.map((node) => {
            const isSelected = node.id === highlight?.selectedId;
            // Seeded from the built node so the block-kind class survives a restyle: this
            // memo replaces `className` outright, and starting empty would drop the
            // colour the moment anything was selected or filtered. #1982
            const nodeClasses: string[] = node.className === undefined ? [] : [node.className];
            if (isSelected) {
                nodeClasses.push(SELECTED_NODE_CLASS);
            } else if (highlight) {
                const relation = highlight.relationByNodeId.get(node.id);
                if (relation) {
                    nodeClasses.push(NODE_CLASS_BY_RELATION[relation]);
                }
            }
            // Selection outranks the filter: the anchor stays lit even while a
            // search dims everything around it. A device operation follows the
            // operation holding it — React Flow renders children as siblings, so
            // without this they would dim inside a lit parent and read as a
            // rendering fault rather than as "these didn't match".
            //
            // A fan's container follows its members, which is the same clause read
            // the other way up: the container is chrome and cannot match, so a search
            // for a weight load left a ghost box at 18% around two fully lit nodes.
            // #2028
            if (
                matchedIds &&
                (isSelected ||
                    matchedIds.has(node.id) ||
                    (node.type === OpGraphNodeType.DEVICE_OP && matchedIds.has(String(node.data.operationId))) ||
                    (node.type === OpGraphNodeType.WEIGHT_GROUP && fanContainerEnclosesMatch(node.id, matchedIds)))
            ) {
                nodeClasses.push(MATCHED_NODE_CLASS);
            }
            if (criticalPathNodeIds?.has(node.id)) {
                nodeClasses.push(CRITICAL_PATH_NODE_CLASS);
            }
            if (revealedNodeIds?.has(node.id)) {
                nodeClasses.push(REVEALED_NODE_CLASS);
            }
            const className = nodeClasses.length > 0 ? nodeClasses.join(' ') : undefined;
            // Custom properties only, so perf stacks with selection, the
            // highlight and the inherited filter dim instead of displacing any.
            const perfStyle = perfStyleByNodeId?.get(node.id);
            const buriedMatchCount = matches.buriedCountById.get(node.id) ?? 0;
            const hotRank = hotRankByNodeId?.get(node.id);
            let nextData = node.data;
            if (buriedMatchCount > 0 && nextData.buriedMatchCount !== buriedMatchCount) {
                nextData = { ...nextData, buriedMatchCount };
            }
            if (hotRank !== undefined && nextData.hotRank !== hotRank) {
                nextData = { ...nextData, hotRank };
            }

            if (className === undefined && perfStyle === undefined && nextData === node.data) {
                return node;
            }

            // A drag frame hands back a new array with one new node object, so a
            // node dressed again here would lose the identity React Flow diffs
            // on. Both inputs are stable — the patches are rebuilt only when the
            // scores change — so an untouched node hits the cache and keeps the
            // object it was given.
            const cached = styledNodeCache.get(node);
            const hasSameChips =
                cached !== undefined &&
                cached.styled.data.buriedMatchCount === nextData.buriedMatchCount &&
                cached.styled.data.hotRank === nextData.hotRank;
            if (hasSameChips && cached.className === className && cached.perfStyle === perfStyle) {
                return cached.styled;
            }

            const styled = {
                ...node,
                // The cached data when only the class or the bar changed, so a restyle doesn't re-render the node.
                data: hasSameChips ? cached.styled.data : nextData,
                ...(perfStyle ? { style: { ...node.style, ...perfStyle } } : {}),
                ...(className === undefined ? {} : { className }),
                // Selection is mirrored into React Flow's own flag so its keyboard
                // handler reads the same selection the app holds: Escape on the
                // selected node has to register as an unselect, and Enter on it as
                // a no-op. Nothing else ever sets `selected`, since select changes
                // are dropped.
                ...(isSelected ? { selected: true } : {}),
            };
            styledNodeCache.set(node, { className, perfStyle, styled });
            return styled;
        });
    }, [
        nodes,
        highlight,
        matchedIds,
        matches.buriedCountById,
        perfStyleByNodeId,
        criticalPathNodeIds,
        styledNodeCache,
        revealedNodeIds,
        hotRankByNodeId,
    ]);

    const styledEdges = useMemo(() => {
        if (!highlight && !matchedIds && !criticalPathEdgeIds) {
            return edges;
        }
        return edges.map((edge) => {
            const relation = highlight?.relationByEdgeId.get(edge.id);
            const edgeClasses: string[] = [];
            if (relation) {
                edgeClasses.push(EDGE_CLASS_BY_RELATION[relation]);
            }
            if (criticalPathEdgeIds?.has(edge.id)) {
                edgeClasses.push(CRITICAL_PATH_EDGE_CLASS);
            }
            // An edge between two matches stays lit so the matched subset is
            // traceable; a selection edge outranks the filter either way.
            if (matchedIds && (relation || bothEndsMatched(edge, matchedIds, nodeIdByOperationId))) {
                edgeClasses.push(MATCHED_EDGE_CLASS);
            }
            return edgeClasses.length > 0 ? { ...edge, className: edgeClasses.join(' ') } : edge;
        });
    }, [edges, highlight, matchedIds, criticalPathEdgeIds, nodeIdByOperationId]);

    const handleNodeClick = useCallback(
        (_event: ReactMouseEvent, node: OpGraphFlowNode) => {
            // React Flow still reports a click on a node it will not select, and the
            // fan container's `operationId` is its first member — so without this the
            // box answered for one of the nodes inside it. Its fold pill is the only
            // thing on it that does anything. #2028
            if (node.type === OpGraphNodeType.WEIGHT_GROUP) {
                return;
            }
            selectOperation(node.data.operationId);
        },
        [selectOperation],
    );

    const handleNodeDoubleClick = useCallback(
        (_event: ReactMouseEvent, node: OpGraphFlowNode) => {
            if (node.data.blockInstanceId !== undefined) {
                toggleBlockExpansion(node.data.blockInstanceId);
                return;
            }
            // The innermost open owner. Taking the first map to answer folded the
            // grouping block a fan member happened to sit in, rather than the fan
            // whose container is drawn around the node the reader clicked.
            const instance = ownersOf(node.data.operationId).find((owner) => isBlockExpanded(owner.instanceId));
            if (instance !== undefined) {
                toggleBlockExpansion(instance.instanceId);
            }
        },
        [ownersOf, isBlockExpanded, toggleBlockExpansion],
    );

    const handlePaneClick = useCallback(() => {
        setSelectedOperationId(null);
    }, []);

    // Cached rather than read per enter: sweeping a dense graph crosses node
    // boundaries many times a second, each fire follows a commit that moved the
    // tooltip, so the read flushes layout for the whole graph DOM — the one cost
    // that scales with node count. The box only moves on resize, scroll, and
    // panel open/close, the last of which resizes the container. #1880
    useEffect(() => {
        const container = containerRef.current;
        if (container === null || !isPerfOverlayActive) {
            return undefined;
        }
        const readBounds = () => {
            containerBoundsRef.current = container.getBoundingClientRect();
        };
        readBounds();
        window.addEventListener('resize', readBounds);
        // Capture: an ancestor scrolling moves the box without scrolling the window.
        window.addEventListener('scroll', readBounds, true);
        // Matches `ChipCongestionCanvas`: jsdom and older browsers without it keep
        // the box read above, refreshed by the two listeners.
        // eslint-disable-next-line compat/compat
        const observer = typeof window.ResizeObserver === 'function' ? new window.ResizeObserver(readBounds) : null;
        observer?.observe(container);
        return () => {
            observer?.disconnect();
            window.removeEventListener('resize', readBounds);
            window.removeEventListener('scroll', readBounds, true);
            containerBoundsRef.current = null;
        };
    }, [isPerfOverlayActive]);

    const handleNodeMouseEnter = useCallback((event: ReactMouseEvent, node: OpGraphFlowNode) => {
        // The same reason the click path ignores it: the container's `operationId` is
        // its first member's, so a hover over the box reported that member's duration
        // and rank as though the box were an operation. Cleared rather than returned,
        // so a tooltip the previous node left behind does not sit over chrome. #2028
        if (node.type === OpGraphNodeType.WEIGHT_GROUP) {
            setPerfHover(null);
            return;
        }
        const bounds = containerBoundsRef.current ?? containerRef.current?.getBoundingClientRect();
        if (!bounds) {
            return;
        }
        setPerfHover({
            operationId: node.data.operationId,
            memberOperationIds: node.data.memberOperationIds,
            x: event.clientX - bounds.left,
            y: event.clientY - bounds.top,
        });
    }, []);

    const handleNodeMouseLeave = useCallback(() => setPerfHover(null), []);

    // Switching off mid-hover would otherwise strand a hover that came back, at
    // a stale position, the next time the overlay was switched on.
    const handlePerfOverlayChange = useCallback((next: boolean) => {
        setIsPerfOverlayEnabled(next);
        setPerfHover(null);
    }, []);

    const handleCriticalPathChange = useCallback(
        (next: boolean) => setCriticalPathScope(next ? reportScope : null),
        [setCriticalPathScope, reportScope],
    );

    const perfHoverLabel = useMemo(
        () => (isPerfOverlayActive && perfHover !== null ? getPerfHoverLabel(perfOverlay, perfHover) : null),
        [isPerfOverlayActive, perfHover, perfOverlay],
    );

    const selectedBlock = useMemo(() => {
        if (selectedOperationId === null) {
            return null;
        }
        // The folded owner, because only that one is the node on screen. Picking by
        // insertion order described a block the reader cannot see, so the panel fell
        // through to the operation and a clicked fan reported its first member while
        // the pill carried the selection ring.
        //
        // Outermost of them, the reverse of what the fold gesture wants, and the one
        // case where the two differ: folding a grouping block updates
        // `expandedBlockIds` a render before the rebuild that stops the fan forming,
        // so for that render both owners are folded. The block is the answer there —
        // it is what the reader just folded, and the fan is about to be absorbed into
        // it. #2028
        const folded = ownersOf(selectedOperationId).filter((owner) => !isBlockExpanded(owner.instanceId));
        return folded.at(-1) ?? null;
    }, [selectedOperationId, ownersOf, isBlockExpanded]);

    const selectedPerfAggregate =
        selectedOperationId === null ? undefined : perfOverlay.aggregatesByOpId.get(selectedOperationId);
    const selectedPerfDeviceTimeNs = useMemo(() => {
        if (!isPerfOverlayActive) {
            return undefined;
        }
        if (selectedBlock === null) {
            return selectedPerfAggregate?.deviceTimeNs;
        }
        const { totalNs, linkedCount } = summariseMemberDeviceTime(
            selectedBlock.operationIds,
            (memberId) => perfOverlay.aggregatesByOpId.get(memberId)?.deviceTimeNs,
        );
        return linkedCount > 0 ? totalNs : undefined;
    }, [isPerfOverlayActive, selectedBlock, selectedPerfAggregate, perfOverlay]);

    const isPanelOpen = isDetailsPanelOpen(selectedOperationId, isBuilding);
    const isSideStretched = isSideStretchedFor(selectedOperationId);

    const containerClassName = [
        'operation-graph-react-flow',
        ...(matchedIds ? [FILTERING_CLASS] : []),
        ...(hasCriticalPath ? [CRITICAL_PATH_CLASS] : []),
        ...(isDimUnrelatedEdges && highlight !== null ? [DIM_UNRELATED_EDGES_CLASS] : []),
    ].join(' ');

    return (
        <div
            className={containerClassName}
            ref={containerRef}
        >
            {isBuilding ? (
                <div className='operation-graph-react-flow-loader'>
                    <LoadingSpinner />
                </div>
            ) : null}
            <OpGraphToolbar
                filterRef={filterRef}
                query={filterQuery}
                onQueryChange={handleQueryChange}
                mode={filterMode}
                onModeChange={handleModeChange}
                isRegexInvalid={filterMatcher?.isRegexInvalid ?? false}
                matchCount={matches.operationIdsInOrder.length}
                currentMatchIndex={currentMatchIndex}
                onPrevMatch={goToPreviousMatch}
                onNextMatch={goToNextMatch}
                selectedOperationId={selectedOperationId}
                previousOperationId={previousOperationId}
                nextOperationId={nextOperationId}
                onGoToOperation={selectOperation}
                onCenterOperation={centerOperation}
                hideDeallocate={hideDeallocate}
                onHideDeallocateChange={handleHideDeallocateChange}
                isDimUnrelatedEdges={isDimUnrelatedEdges}
                onDimUnrelatedEdgesChange={setIsDimUnrelatedEdges}
                hiddenMatchCount={matches.hiddenMatchCount}
                hasBlocks={detectedBlocks.length > 0}
                grouping={grouping}
                onGroupingChange={handleGroupingChange}
                groupingBlockCount={detectedBlocks.length}
                collapseWeightLoads={collapseWeightLoads}
                onCollapseWeightLoadsChange={setCollapseWeightLoads}
                areAllBlocksExpanded={areAllBlocksExpanded}
                areAllBlocksCollapsed={areAllBlocksCollapsed}
                onExpandAllBlocks={expandAllBlocks}
                onCollapseAllBlocks={collapseAllBlocks}
                isPerfOverlayActive={isPerfOverlayActive}
                onPerfOverlayChange={handlePerfOverlayChange}
                isCriticalPathActive={isCriticalPathActive}
                onCriticalPathChange={handleCriticalPathChange}
                isHotOpsActive={isHotOpsActive}
                onHotOpsChange={setIsHotOpsEnabled}
                perfOverlayStatus={perfOverlay.status}
                linkedOpCount={perfOverlay.linkedOpCount}
                totalOpCount={perfOverlay.totalOpCount}
                isDisabled={isBuilding}
            />
            <OpGraphExpansionContext.Provider value={toggleOperationExpansion}>
                <OpGraphLoadingOperationsContext.Provider value={loadingOperationIds}>
                    <OpGraphBlockExpansionContext.Provider value={toggleBlockExpansion}>
                        <ReactFlow<OpGraphFlowNode, OpGraphFlowEdge>
                            nodes={styledNodes}
                            edges={styledEdges}
                            nodeTypes={NODE_TYPES}
                            edgeTypes={EDGE_TYPES}
                            onNodesChange={handleNodesChange}
                            onEdgesChange={onEdgesChange}
                            onNodeClick={handleNodeClick}
                            onNodeDoubleClick={handleNodeDoubleClick}
                            onPaneClick={handlePaneClick}
                            onNodeMouseEnter={isPerfOverlayActive ? handleNodeMouseEnter : undefined}
                            // Always attached so any exit clears a hover the overlay left
                            // behind; clearing a null hover bails out of the render.
                            onNodeMouseLeave={handleNodeMouseLeave}
                            minZoom={MIN_ZOOM}
                            maxZoom={MAX_ZOOM}
                            nodesConnectable={false}
                            selectNodesOnDrag={false}
                            // The graph is a read-only view of a report, but React Flow's
                            // stock delete key still reaches `onNodesChange`, so a selected
                            // node can be removed until the next relayout puts it back.
                            deleteKeyCode={null}
                            proOptions={{ hideAttribution: true }}
                        >
                            <Background />
                            <Controls />
                            {/* Docked left rather than in React Flow's default corner, which the
                        side column covers whenever the details or a long list are open. */}
                            <MiniMap
                                pannable
                                position='bottom-left'
                            />
                        </ReactFlow>
                    </OpGraphBlockExpansionContext.Provider>
                </OpGraphLoadingOperationsContext.Provider>
            </OpGraphExpansionContext.Provider>
            <div className='op-graph-bottom-band'>
                {isCriticalPathActive && hasCriticalPath && !isBuilding ? (
                    <CriticalPathAnnotation
                        opCount={criticalPath.opCount}
                        totalNs={criticalPath.totalNs}
                        measuredNs={perfOverlay.totalNs}
                        isPartial={criticalPath.hasCycle}
                    />
                ) : null}
                {isPerfOverlayActive && !isBuilding ? (
                    <PerfOverlayLegend
                        minNs={perfRangeMinNs}
                        maxNs={perfRangeMaxNs}
                    />
                ) : null}
            </div>
            {perfHoverLabel !== null && perfHover !== null ? (
                // Pointer-only, and `role='tooltip'` would promise a relationship no
                // `aria-describedby` provides. The panel's Kernel duration row carries
                // the same figure and is reachable by keyboard, so this stays decorative
                // rather than advertising a path assistive tech cannot follow. #1880
                <div
                    className='op-graph-perf-hover'
                    style={{ left: perfHover.x, top: perfHover.y }}
                    aria-hidden='true'
                >
                    {perfHoverLabel}
                </div>
            ) : null}
            {isPanelOpen || isHotOpsActive ? (
                <div className={classNames(SIDE_CLASS, { [SIDE_STRETCHED_CLASS]: isSideStretched })}>
                    {/* Mounted through a build so a relayout keeps the list's scroll. #2088 */}
                    {isHotOpsActive ? (
                        <OpGraphHotOpsPanel
                            rows={hotOpRows}
                            linkedOpCount={perfOverlay.linkedOpCount}
                            totalNs={perfOverlay.totalNs}
                            minNs={perfRangeMinNs}
                            maxNs={perfRangeMaxNs}
                            selectedOperationId={selectedOperationId}
                            onSelectOperation={selectListedOperation}
                            isInert={isBuilding}
                        />
                    ) : null}
                    {isPanelOpen ? (
                        <OpGraphInfoPanel
                            operationId={selectedOperationId}
                            operationById={operationById}
                            summaryById={summaryById}
                            operationNamesById={drawnOperationNamesById}
                            onLocateOperation={centerOperation}
                            isPerfOverlayActive={isPerfOverlayActive}
                            perfDeviceTimeNs={selectedPerfDeviceTimeNs}
                            perfColor={
                                selectedBlock === null && selectedPerfDeviceTimeNs !== undefined
                                    ? getPerfColorForNs(selectedPerfDeviceTimeNs, perfRangeMinNs, perfRangeMaxNs)
                                    : undefined
                            }
                            block={selectedBlock}
                        />
                    ) : null}
                </div>
            ) : null}
        </div>
    );
};

const OperationGraphReactFlow = (props: OperationGraphReactFlowProps) => (
    <ReactFlowProvider>
        <OperationGraphInner {...props} />
    </ReactFlowProvider>
);

export default memo(OperationGraphReactFlow);
