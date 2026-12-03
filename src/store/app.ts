// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { atomWithStorage, createJSONStorage, selectAtom } from 'jotai/utils';
import { PrimitiveAtom, SetStateAction, Setter, atom } from 'jotai';
import { NumberRange, TabId } from '@blueprintjs/core';
import { Id } from 'react-toastify';
import { TAB_IDS } from '../definitions/BufferSummary';
import { ListStates } from '../definitions/VirtualLists';
import { Signpost } from '../model/Signpost';
import { PerfTabIds } from '../definitions/Performance';
import { ReportFolder, ReportLocation } from '../definitions/Reports';
import { ReportKind, ReportSource } from '../definitions/EventLogEvent';
import { ReportScope } from '../definitions/ReportScope';
import { REPORT_LINKS_STORAGE_KEY } from '../definitions/ReportLinks';
import { getFolderReportId } from '../functions/reportLinks';
import { ReportLink } from '../model/ReportLinks';
import { ColumnKeys } from '../definitions/PerfTable';
import { TypedPerfTableRow } from '../model/PerfTable';
import { DurationBucket } from '../definitions/PerfDurationHistogram';
import { BufferType } from '../model/BufferType';
import { StackedGroupBy } from '../definitions/StackedPerfTable';
import { SortingOptions } from '../definitions/SortingOptions';
import { DEFAULT_TOP_N_COUNT, TopNAnnotationMode } from '../definitions/TopNAnnotations';
import isValidNumber from '../functions/isValidNumber';
import { pruneToValidValues } from '../functions/perfChipFilters';
import {
    DEFAULT_HOT_OPS_SETTINGS,
    HOT_OPS_ENABLED_STORAGE_KEY,
    HOT_OPS_MARKING_KEYS,
    HOT_OPS_SETTINGS_STORAGE_KEY,
    HotOpsMarking,
    HotOpsSettings,
} from '../definitions/HotOps';
import { parseHotOpsEnabled, parseHotOpsSettings } from '../functions/hotOpsSettings';
import { MlirServerConnection } from '../model/MlirServer';
import { MlirFileResult, MlirLoadedReport } from '../model/MLIRJsonModel';
import { aggregateFileTransferProgress, fileTransferRegistryAtom } from './fileTransferRegistry';

// App state
export const activeToastAtom = atom<Id | null>(null);
export const selectedAddressAtom = atom<number | null>(null);
export const selectedTensorIdAtom = atom<number | null>(null);
// Any part of a buffer focus being set: its toast, an address (0 included) or a tensor. #2042
export const isBufferFocusedAtom = atom(
    (get) =>
        get(activeToastAtom) !== null ||
        isValidNumber(get(selectedAddressAtom)) ||
        isValidNumber(get(selectedTensorIdAtom)),
);
export const listStatesAtom = atom<ListStates | null>(null);
export const selectedBufferColourAtom = atom<string | null>(null);
// File transfer registry atoms — defined in store/fileTransferRegistry.ts (see comment there);
// re-exported here so shared atoms remain discoverable via store/app.ts.
export {
    clearAllFileTransferProgress,
    clearFileTransferProgressForSource,
    clearFileTransferProgressForSourceIfInactive,
    clearStaleRemoteSyncOnReconnect,
    fileTransferProgressBySourceAtom,
    fileTransferRegistryAtom,
    getInactiveFileTransferProgress,
    setFileTransferProgressForSource,
} from './fileTransferRegistry';

export const fileTransferProgressAtom = atom((get) => aggregateFileTransferProgress(get(fileTransferRegistryAtom)));
export const showDeallocationReportAtom = atom(false);
export const showHexAtom = atomWithStorage('showHex', false); // Used in Buffers and Operation Details
export const showMemoryRegionsAtom = atomWithStorage('showMemoryRegions', true); // Used in Buffers and Operation Details
export const renderMemoryLayoutAtom = atomWithStorage('renderMemoryLayout', false); // Used in Buffers and Operation Details

// App shell / navigation
// Persisted because a rail width is a stable preference rather than session state.
// `getOnInit` because this one drives the app shell's layout: without it a user who
// collapsed the rail renders it expanded first and the page beside it reflows on every
// load.
export const isNavigationCollapsedAtom = atomWithStorage('navigationCollapsed', false, undefined, {
    getOnInit: true,
});

// Reports (excluding NPE/MLIR)
export const profilerReportLocationAtom = atom<ReportLocation | null>(null);
export const activeProfilerReportAtom = atom<ReportFolder | null>(null);
export const operationRangeAtom = atom<NumberRange | null>(null);
export const selectedOperationRangeAtom = atom<NumberRange | null>(null);
export const performanceReportLocationAtom = atom<ReportLocation | null>(null);
export const activePerformanceReportAtom = atom<ReportFolder | null>(null);
/**
 * Folder the active performance report occupies on disk, which is what the API's
 * `?name=` parameter addresses a report by. `reportName` cannot stand in: it is the
 * report's own name, so for a synced multihost report it lacks the `_rank<N>`
 * qualifier that tells one rank of a launch from another.
 */
export const activePerformanceReportFolderNameAtom = atom((get) => {
    return getFolderReportId(get(activePerformanceReportAtom));
});
/**
 * The two kinds of report the app holds one of at a time: each has its own cached queries
 * (`dropReportCaches`), and its `report_loaded` waits for its data to load (#2343).
 */
export type SettledReportKind = ReportKind.PROFILER | ReportKind.PERFORMANCE;
export interface PendingReportLoad {
    /** The `path` of the report folder that was chosen, so a settle for another report is ignored. */
    path: string;
    source: ReportSource;
}
/**
 * A report chosen inside the visualizer whose load event is not recorded yet. Choosing a
 * report only sets this; `useReportLoadSettlement` records the event once the report's
 * data settles. A restored report never gets one, so it records nothing.
 */
export const pendingReportLoadsAtom = atom<Partial<Record<SettledReportKind, PendingReportLoad>>>({});
/** True while a report select/mount is awaiting confirmation of the active report. */
export const isActivatingReportAtom = atom(false);
// Persisted memory↔performance report pairs (linked and unlinked). Many-to-many
// by canonical folder id; surfaced as linked/unknown/unlinked badges in pickers.
// Storage key bumped so pre-status / pre-id-scheme entries are discarded (no migration).
export const reportLinksAtom = atomWithStorage<ReportLink[]>(REPORT_LINKS_STORAGE_KEY, []);
export const performanceRangeAtom = atom<NumberRange | null>(null);
export const selectedPerformanceRangeAtom = atom<NumberRange | null>(null);

// Operations route
export const shouldCollapseAllOperationsAtom = atom(false);
export const operationListFilterAtom = atom('');
export const selectedDeviceOperationsAtom = atom<Set<string>>(new Set<string>());
export const showOperationErrorsOnlyAtom = atom(false);
export const shouldSortByIDAtom = atom<SortingOptions>(SortingOptions.ASCENDING);
export const shouldSortDurationAtom = atom<SortingOptions>(SortingOptions.OFF);

// Operation details route
export const isFullStackTraceAtom = atom(false);

// Operation graph route
// Holds the reports the highlight was switched on for, or null for off. Carrying
// the scope rather than a bare flag makes a stale intent inert on sight: a report
// swap stops it matching in the same render, so no frame can outlive its data
// while the view gets around to clearing the intent. Never persisted, since the
// highlight only reads on a READY perf overlay. #1613
//
// Module scope, so the intent outlives leaving `/graphtree` and coming back — the
// report it names is what invalidates it, not the view's lifetime. The perf
// overlay's own flag is local `useState` and does not survive that trip, and the
// slowest-operations switch below lasts the browser session; the three deliberately
// differ until #1903 decides whether they should agree.
export const criticalPathScopeAtom = atom<ReportScope | null>(null);

// Read back through a parser, since a session can outlive the build that stored the value.
const parsedSessionStorage = <Value>(parse: (stored: unknown) => Value) => {
    const storage = createJSONStorage<Value>(() => sessionStorage);
    return { ...storage, getItem: (key: string, initialValue: Value) => parse(storage.getItem(key, initialValue)) };
};

// Session-scoped like `mlirNodeBodyToggles`: how the list reads is a preference for this sitting.
// The switch is its own atom so the list's settings don't re-render the graph that reads it. #1612, #1903
export const isHotOpsEnabledAtom = atomWithStorage<boolean>(
    HOT_OPS_ENABLED_STORAGE_KEY,
    false,
    parsedSessionStorage(parseHotOpsEnabled),
);
export const hotOpsSettingsAtom = atomWithStorage<HotOpsSettings>(
    HOT_OPS_SETTINGS_STORAGE_KEY,
    DEFAULT_HOT_OPS_SETTINGS,
    parsedSessionStorage(parseHotOpsSettings),
);
// What the graph reads to badge the listed ops: null while marking is off, and unchanged
// by a re-sort, so neither re-renders the graph. #2085
export const hotOpsMarkingAtom = selectAtom(
    hotOpsSettingsAtom,
    ({ markOnGraph, limit, hideUnlinked }): HotOpsMarking | null => (markOnGraph ? { limit, hideUnlinked } : null),
    (previous, next) =>
        previous === next ||
        (previous !== null && next !== null && HOT_OPS_MARKING_KEYS.every((key) => previous[key] === next[key])),
);

// Tensors route
export const shouldCollapseAllTensorsAtom = atom(false);
export const tensorBufferTypeFiltersAtom = atom<(BufferType | null)[]>([]);
export const tensorListFilterAtom = atom('');
export const showHighConsumerTensorsAtom = atom(false);
export const showLateDeallocatedTensorsAtom = atom(false);
export const shouldSortBySizeAtom = atom<SortingOptions>(SortingOptions.OFF);

// Buffers route
export const selectedBufferSummaryTabAtom = atom<TAB_IDS>(TAB_IDS.L1);
export const showBufferSummaryZoomedAtom = atomWithStorage('showBufferSummary', false);
// Top-N op annotation on the buffer summary chart (#1517). Mode and N persist
// across sessions because they're stable user preferences; the on/off toggle
// stays in-memory and persists for the lifetime of the loaded session — the
// per-mode availability machinery in the controls grays the switch out when
// the active mode goes UNAVAILABLE / UNLINKED / NO_DATA on report change, so
// a previously-enabled toggle never produces ghost annotations.
export const topNAnnotationEnabledAtom = atom<boolean>(false);
export const topNAnnotationModeAtom = atomWithStorage<TopNAnnotationMode>(
    'topNAnnotationMode',
    TopNAnnotationMode.PERF_TIME,
);
export const topNAnnotationCountAtom = atomWithStorage<number>('topNAnnotationCount', DEFAULT_TOP_N_COUNT);

// Performance route
/**
 * Folder ids of the comparison reports, from `getFolderReportId`: the same `?name=` value
 * `activePerformanceReportFolderNameAtom` holds, never a display name.
 */
export const comparisonPerformanceReportListAtom = atom<string[] | null>(null);
/**
 * The directory `comparisonPerformanceReportListAtom` was picked from. The ids are folder
 * names, which another directory can reuse, so this is what says they still mean the same reports.
 */
export const comparisonPerformanceReportDirectoryAtom = atom<string | null>(null);
export const perfSelectedTabAtom = atom<TabId>(PerfTabIds.TABLE);
export const isStackedViewAtom = atom(false);
// One constant so an unset range keeps its identity across reads, and a consumer
// comparing the array by reference sees no change.
const NO_SIGNPOST_RANGE: (Signpost | null)[] = [null, null];
interface SignpostRangeSelection {
    reportFolder: string | null;
    reportLocation: ReportLocation | null;
    range: (Signpost | null)[];
}
const signpostRangeSelectionAtom = atom<SignpostRangeSelection>({
    reportFolder: null,
    reportLocation: null,
    range: NO_SIGNPOST_RANGE,
});
/**
 * `[start, end]` signposts the performance view is narrowed to, for the report they
 * were chosen on. A range names signposts, and another report need not hold them:
 * the API refuses a name a report lacks, so a range carried across a report switch
 * would turn the new report (and every comparison fetched with it) into an error.
 * Reading it against any other report gives no range; switching back restores it,
 * unless a range has since been chosen on another report.
 *
 * A report is its folder and its location: a local and a remote copy can share a
 * folder name and differ in content (see `performanceReportQueryKey`).
 */
export const filterBySignpostAtom = atom(
    (get) => {
        const selection = get(signpostRangeSelectionAtom);
        const isSameReport =
            selection.reportFolder === get(activePerformanceReportFolderNameAtom) &&
            selection.reportLocation === get(performanceReportLocationAtom);

        return isSameReport ? selection.range : NO_SIGNPOST_RANGE;
    },
    (get, set, update: SetStateAction<(Signpost | null)[]>) => {
        const range = typeof update === 'function' ? update(get(filterBySignpostAtom)) : update;

        set(signpostRangeSelectionAtom, {
            reportFolder: get(activePerformanceReportFolderNameAtom),
            reportLocation: get(performanceReportLocationAtom),
            range,
        });
    },
);
export const hideHostOpsAtom = atom(true);
export const mathFilterListAtom = atom<TypedPerfTableRow['math_fidelity'][]>([]);
export const rawOpCodeFilterListAtom = atom<TypedPerfTableRow['raw_op_code'][]>([]);
export const bufferTypeFilterListAtom = atom<TypedPerfTableRow['buffer_type'][]>([]);
export const layoutFilterListAtom = atom<TypedPerfTableRow['layout'][]>([]);
export const opCategoryFilterListAtom = atom<TypedPerfTableRow['op_category'][]>([]);
// Selected duration buckets, keyed by each bucket's lower bound in microseconds. bucketIndex
// is an offset from the dataset's lowest decade, so it would shift meaning as rows change.
export const durationBucketFilterListAtom = atom<DurationBucket['minUs'][]>([]);

/** The chip filters that match on one field of a row; the duration filter matches on a range. */
export type PerfChipFilterKey = 'raw_op_code' | 'math_fidelity' | 'buffer_type' | 'layout' | 'op_category';
export type PerfChipFilterSelections = { [K in PerfChipFilterKey]: TypedPerfTableRow[K][] };
export type PerfChipFilterValidValues = { [K in PerfChipFilterKey]: ReadonlySet<NonNullable<TypedPerfTableRow[K]>> };

// Annotated rather than `satisfies`: the mapped type is what lets a generic key index this as its
// own field's atom, so an atom cannot be paired with another field's values.
export const PERF_CHIP_FILTER_ATOMS: { [K in PerfChipFilterKey]: PrimitiveAtom<TypedPerfTableRow[K][]> } = {
    raw_op_code: rawOpCodeFilterListAtom,
    math_fidelity: mathFilterListAtom,
    buffer_type: bufferTypeFilterListAtom,
    layout: layoutFilterListAtom,
    op_category: opCategoryFilterListAtom,
};
export const PERF_CHIP_FILTER_KEYS = Object.keys(PERF_CHIP_FILTER_ATOMS) as PerfChipFilterKey[];

// A literal rather than a loop over the keys, so a new key fails to compile until it is read here.
export const perfChipFilterSelectionsAtom = atom<PerfChipFilterSelections>((get) => ({
    raw_op_code: get(PERF_CHIP_FILTER_ATOMS.raw_op_code),
    math_fidelity: get(PERF_CHIP_FILTER_ATOMS.math_fidelity),
    buffer_type: get(PERF_CHIP_FILTER_ATOMS.buffer_type),
    layout: get(PERF_CHIP_FILTER_ATOMS.layout),
    op_category: get(PERF_CHIP_FILTER_ATOMS.op_category),
}));

const prunePerfChipFilter = <K extends PerfChipFilterKey>(
    set: Setter,
    key: K,
    validValuesByKey: PerfChipFilterValidValues,
) => set(PERF_CHIP_FILTER_ATOMS[key], (currentFilters) => pruneToValidValues(validValuesByKey[key], currentFilters));

const clearPerfChipFilter = <K extends PerfChipFilterKey>(set: Setter, key: K) => set(PERF_CHIP_FILTER_ATOMS[key], []);

/** Drops each chip filter's selections that the current rows can no longer offer. */
export const prunePerfChipFiltersAtom = atom(null, (_get, set, validValuesByKey: PerfChipFilterValidValues) => {
    PERF_CHIP_FILTER_KEYS.forEach((key) => prunePerfChipFilter(set, key, validValuesByKey));
});

/** Clears every PerfReport chip filter, the duration filter included although it has no row key. */
export const resetPerfChipFiltersAtom = atom(null, (_get, set) => {
    PERF_CHIP_FILTER_KEYS.forEach((key) => clearPerfChipFilter(set, key));
    set(durationBucketFilterListAtom, []);
});
export const mergeDevicesAtom = atom<boolean>(true);
export const tracingModeAtom = atom<boolean>(false);
export const stackedGroupByAtom = atom<StackedGroupBy>(StackedGroupBy.OP);
// Valid only while the modal tensor drawer is open — the backdrop blocks perf-tab switching,
// so a selection can't leak across reports. Cleared with chip filters on active-report change
// (useResetPerfTableSessionState / Performance.tsx) and on drawer close / row removal /
// unsynced reports (PerfTable.tsx).
export const selectedPerfRowIdAtom = atom<number | null>(null);
// Persisted globally (atomWithStorage) by design: a user's preferred column layout follows them across reports
export const hiddenPerfTableColumnsAtom = atomWithStorage<ColumnKeys[]>('hiddenPerfTableColumns', []);

// NPE
export const activeNpeOpTraceAtom = atom<string | null>(null);
export const altCongestionColorsAtom = atomWithStorage('altCongestionColors', false);

// MLIR
// Session-loaded MLIR reports (0–2). Index 0 is persisted/nav-active.
export const mlirLoadedReportsAtom = atom<MlirLoadedReport[]>([]);
// Derived for nav, restore, and FileInput label. Writing replaces the list with
// a name-only primary (reload fetch) or clears it.
export const activeMlirJsonAtom = atom(
    (get) => get(mlirLoadedReportsAtom)[0]?.name ?? null,
    (get, set, name: string | null) => {
        if (name === null) {
            set(mlirLoadedReportsAtom, []);
            return;
        }
        const current = get(mlirLoadedReportsAtom);
        // Keep in-memory primary data and split peers when re-asserting the same
        // active name (restore used to replace the list with `{ data: null }`).
        if (current[0]?.name === name && current[0]?.data) {
            return;
        }
        set(mlirLoadedReportsAtom, [{ name, data: null }]);
    },
);
export const mlirFileResultsAtom = atom<MlirFileResult[] | null>(null);
export const mlirFileResultsOpenAtom = atom(false);
export const mlirRetryFilesAtom = atom<File[] | null>(null);
// Bumped on each two-file View so the MLIR route can auto-open split again
// after the user previously dismissed it for the same peer.
export const mlirSplitViewEpochAtom = atom(0);
export const mlirServersAtom = atomWithStorage<MlirServerConnection[]>('mlirServers', []);
export const selectedMlirServerAtom = atomWithStorage<MlirServerConnection | null>('selectedMlirServer', null);
export const mlirNodeDetailsCollapsedAtom = atomWithStorage<{ attrs: boolean; inputs: boolean; outputs: boolean }>(
    'mlirNodeDetailsCollapsed',
    { attrs: false, inputs: true, outputs: true },
);
// Session-scoped so the view opens uncluttered after a browser restart —
// deliberately different lifetime from the neighbouring `mlirNodeDetailsCollapsed`
// (which is a stable structural preference that survives sessions).
export const mlirNodeBodyTogglesAtom = atomWithStorage<{ location: boolean; shapes: boolean }>(
    'mlirNodeBodyToggles',
    { location: false, shapes: false },
    createJSONStorage(() => sessionStorage),
);
