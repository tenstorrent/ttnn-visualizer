// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Helmet } from 'react-helmet-async';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Callout, Intent, NumberRange, Size, Tab, Tabs } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { useAtom, useAtomValue } from 'jotai';
import { HttpStatusCode } from 'axios';
import getResponseError from '../functions/getResponseError';
import { getFolderReportId } from '../functions/reportLinks';
import {
    useL1PressureByOperation,
    useOpToPerfIdFiltered,
    useOpToPerfIdForPerfTable,
    usePerfComparisonCandidates,
    usePerfMeta,
    usePerfMetas,
    usePerformanceComparisonReport,
    usePerformanceRange,
    usePerformanceReport,
} from '../hooks/useAPI';
import { useResetPerfTableSessionState } from '../hooks/useResetPerfTableSessionState';
import LoadingSpinner from '../components/LoadingSpinner';
import PerformanceReport from '../components/performance/PerfReport';
import {
    activePerformanceReportAtom,
    activePerformanceReportFolderNameAtom,
    comparisonPerformanceReportDirectoryAtom,
    comparisonPerformanceReportListAtom,
    perfSelectedTabAtom,
    selectedPerformanceRangeAtom,
} from '../store/app';
import PerformanceChartsTab from '../components/performance/PerformanceChartsTab';
import { Marker, MarkerColours } from '../definitions/PerfTable';
import { PerfTableRow, TypedPerfTableRow } from '../model/PerfTable';
import { L1PressureStatus } from '../model/L1Pressure';
import { annotatePerfHeuristicFlags } from '../functions/computePerfHeuristicFlags';
import { resolveMaxCores } from '../functions/getCoreCount';
import { enrichRowData } from '../functions/enrichPerfRowData';
import { useAllocationFailures } from '../hooks/useAllocationFailures';
import { useDramFallbacks } from '../hooks/useDramFallbacks';
import { clampSelectionToRange } from '../functions/perfRangeSelection';
import ComparisonReportSelector from '../components/performance/ComparisonReportSelector';
import 'styles/routes/Performance.scss';
import getServerConfig from '../functions/getServerConfig';
import isMultiDeviceReport from '../functions/isMultiDeviceReport';
import { TEST_IDS } from '../definitions/TestIds';
import { ReportFolder } from '../definitions/Reports';
import {
    COMPARISON_LOAD_FAILED_TITLE,
    OpType,
    PERFORMANCE_LOAD_FAILED,
    PerfTabIds,
    SIGNPOST_RANGE_IGNORED_REASON,
    SIGNPOST_RANGE_IGNORED_TITLE,
} from '../definitions/Performance';
import { StackedColumnKeys, StackedPerfRow, TypedStackedPerfRow } from '../definitions/StackedPerfTable';

const INITIAL_TAB_ID = PerfTabIds.TABLE;
const EMPTY_COMPARISON_ROWS: TypedPerfTableRow[][] = [];
const EMPTY_COMPARISON_MAX_CORES: number[] = [];
const NO_COMPARISON_REPORT_ROWS: PerfTableRow[] = [];
const NO_COMPARISON_STACKED_ROWS: StackedPerfRow[] = [];
const NO_FOLDERS: ReportFolder[] = [];
const NO_TYPED_ROWS: TypedPerfTableRow[] = [];

// Rows whose id is not a number, such as a malformed CSV row, fall outside every range.
const sliceToRange = (rows: TypedPerfTableRow[], range: NumberRange | null): TypedPerfTableRow[] =>
    range ? rows.filter((row) => row.id !== null && row.id >= range[0] && row.id <= range[1]) : NO_TYPED_ROWS;

export default function Performance() {
    const [comparisonReportList, setComparisonReportList] = useAtom(comparisonPerformanceReportListAtom);
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);
    const activeReportFolderName = useAtomValue(activePerformanceReportFolderNameAtom);
    const [selectedRange, setSelectedRange] = useAtom(selectedPerformanceRangeAtom);
    const [selectedTabId, setSelectedTabId] = useAtom(perfSelectedTabAtom);
    const [selectedOpCodes, setSelectedOpCodes] = useState<Marker[]>([]);
    const [hasUserChangedOpCodeFilter, setHasUserChangedOpCodeFilter] = useState(false);
    const [appliedOpCodeOptionsKey, setAppliedOpCodeOptionsKey] = useState<string | null>(null);

    const setSelectedOpCodesFromUser = useCallback((update: Marker[] | ((previous: Marker[]) => Marker[])) => {
        setHasUserChangedOpCodeFilter(true);
        setSelectedOpCodes(update);
    }, []);

    const {
        data,
        isLoading: isLoadingPerformance,
        error: perfDataError,
    } = usePerformanceReport(activeReportFolderName);
    const {
        data: comparisonData,
        isLoading: isLoadingComparison,
        failures: comparisonFailures,
        pending: comparisonPending,
    } = usePerformanceComparisonReport();
    const {
        data: comparisonCandidates,
        isSuccess: hasComparisonCandidates,
        isError: hasComparisonCandidatesError,
        isFetchedAfterMount: isComparisonCandidatesFetchedAfterMount,
    } = usePerfComparisonCandidates();
    // A cached listing is served while it refetches, kept after a failed refetch, and
    // left as it is while the query is paused offline, so only one fetched since this
    // listing was asked for says what sits there now.
    const currentComparisonCandidates =
        hasComparisonCandidates && isComparisonCandidatesFetchedAfterMount ? comparisonCandidates : undefined;
    // Without a listing the selectors still show the picks, so they can be removed.
    const folderList =
        comparisonCandidates?.reports ??
        (comparisonCandidates || hasComparisonCandidatesError ? NO_FOLDERS : undefined);
    const comparisonDirectory = useAtomValue(comparisonPerformanceReportDirectoryAtom);
    const perfRange = usePerformanceRange();
    const opIdsMap = useOpToPerfIdFiltered();
    const perfTableOpIdsMap = useOpToPerfIdForPerfTable();
    const l1Pressure = useL1PressureByOperation();
    const l1PressureMap = l1Pressure.data;
    const { listings: allocationFailureListings, allocationFailureByOpId } = useAllocationFailures(perfTableOpIdsMap);
    const dramFallbackByOpId = useDramFallbacks();
    const { data: deviceMeta } = usePerfMeta(activeReportFolderName);
    // Combined to `(MetaData | null)[]` so comparison enrichment memos on stable data, not per-render query objects.
    const comparisonDeviceMetas = usePerfMetas(comparisonReportList);
    // Reserve the column while still loading so it doesn't pop in and shift the table sideways;
    // hide it only once we know the data is genuinely unavailable.
    const hasL1PressureData = l1Pressure.status !== L1PressureStatus.Unavailable;
    const resetPerfTableSessionState = useResetPerfTableSessionState();
    // undefined until first effect run so we skip the mount cycle and clear only on path change
    const previousReportPathRef = useRef<string | null | undefined>(undefined);

    const shouldDisableComparison = getServerConfig()?.SERVER_MODE;

    const perfData = data?.report;
    const stackedData = data?.stacked_report;
    const reportSelectors =
        comparisonReportList && comparisonReportList?.length > 0 ? [...comparisonReportList, null] : [null];
    // A comparison report that could not be read keeps its slot, empty, so every
    // dataset still lines up with the report it came from.
    const comparisonPerfData = useMemo(
        () => comparisonData?.map((d) => d?.report ?? NO_COMPARISON_REPORT_ROWS) || [],
        [comparisonData],
    );
    const comparisonStackedData = useMemo(
        () => comparisonData?.map((d) => d?.stacked_report ?? NO_COMPARISON_STACKED_ROWS) || [],
        [comparisonData],
    );
    const hasHardwareCounters = useMemo(
        () => !!data?.has_hardware_counters || !!comparisonData?.some((report) => report?.has_hardware_counters),
        [data, comparisonData],
    );
    const hasActiveReportCounters = data?.has_hardware_counters === true;
    const isActiveReportMultiDevice = isMultiDeviceReport(data);
    // Reports asked for a signpost range they hold no signposts for come back whole,
    // so their figures are not the window's: name each one rather than let them pass
    // for it. A comparison report captured without signposts is the usual case.
    const reportsShownWhole = useMemo(
        () => [
            ...(data?.signpost_range_ignored && activeReportFolderName ? [activeReportFolderName] : []),
            ...(comparisonReportList ?? []).filter((_, index) => comparisonData?.[index]?.signpost_range_ignored),
        ],
        [data, activeReportFolderName, comparisonReportList, comparisonData],
    );
    const opCodeOptions = useMemo(() => {
        const opCodes = Array.from(
            new Set([
                ...(perfData
                    ?.filter((row) => row.op_type !== OpType.SIGNPOST)
                    .map((row) => row.raw_op_code)
                    .filter((opCode): opCode is string => opCode !== undefined) || []),
                ...(comparisonPerfData
                    ? comparisonPerfData.flatMap((report) =>
                          report
                              .filter((row) => row.op_type !== OpType.SIGNPOST)
                              .map((row) => row.raw_op_code)
                              .filter((opCode): opCode is string => opCode !== undefined),
                      )
                    : []),
            ]),
        );

        return opCodes.map((opCode, index) => ({
            opCode,
            colour: MarkerColours[index],
        }));
    }, [perfData, comparisonPerfData]);

    const opCodeOptionsKey = useMemo(
        () => opCodeOptions.map((o) => `${o.opCode}:${o.colour}`).join('|'),
        [opCodeOptions],
    );

    // Prefer the user's selected range, but don't wait on RangeSlider's initialising effect — when
    // selectedRange is still null (or left over from a disjoint prior report) fall back to
    // the report's full span so we never flash "No data to display" after the skeleton.
    //
    // The same helper the slider clamps its handles with, so the two cannot disagree about
    // what "misses the report" means. Clamping an overhanging selection is row-set neutral
    // here — every row id already lies inside `perfRange` — so only the widen branch, which
    // produces the full-span fallback, changes what the table shows.
    const rangeForTable = useMemo(() => {
        if (!perfRange) {
            return selectedRange;
        }

        if (!selectedRange) {
            return perfRange;
        }

        return clampSelectionToRange(selectedRange[0], selectedRange[1], perfRange[0], perfRange[1]);
    }, [selectedRange, perfRange]);

    // Report finished but range not yet derived (should be rare with the fallback above).
    const isTableLoading = isLoadingPerformance || (!!perfData?.length && rangeForTable === null);
    // A failed read is not loading, but leaves the rows as empty: the footer then drops a refused
    // signpost range, which brings the rows back, or unloads the report.
    const isAwaitingRows = !perfData || isTableLoading;

    // Enriched over the whole report rather than the range, so a slider tick only slices. A
    // program's first call is therefore its first in the report, as `program_cache` decides it.
    const reportTypedRows = useMemo(
        () =>
            perfData
                ? enrichRowData(perfData, perfTableOpIdsMap, {
                      l1PressureByOpId: l1PressureMap,
                      allocationFailureByOpId,
                      dramFallbackByOpId,
                  })
                : NO_TYPED_ROWS,
        [perfData, perfTableOpIdsMap, l1PressureMap, allocationFailureByOpId, dramFallbackByOpId],
    );

    const typedRows = useMemo(() => sliceToRange(reportTypedRows, rangeForTable), [reportTypedRows, rangeForTable]);

    // Resolved from the range: without device meta it falls back to the rows' highest core count,
    // and the whole report's could change the utilisation flags of a narrowed range.
    const maxCores = useMemo(() => resolveMaxCores(deviceMeta, typedRows), [deviceMeta, typedRows]);

    // Flags depend on the range only through `maxCores`, a number, so a tick that keeps the
    // device capacity reuses these and the sliced rows keep their identity.
    const reportFlaggedRows = useMemo(
        () => annotatePerfHeuristicFlags(reportTypedRows, maxCores),
        [reportTypedRows, maxCores],
    );

    const enrichedData = useMemo(
        () => sliceToRange(reportFlaggedRows, rangeForTable),
        [reportFlaggedRows, rangeForTable],
    );

    // Each comparison dataset is thresholded with its own device capacity (meta when
    // available, else row/architecture fallback) so cross-architecture compares stay honest.
    const { enrichedComparisonData, comparisonMaxCores } = useMemo(() => {
        if (!comparisonPerfData?.length) {
            return { enrichedComparisonData: EMPTY_COMPARISON_ROWS, comparisonMaxCores: EMPTY_COMPARISON_MAX_CORES };
        }

        const maxCoresByDataset: number[] = [];
        const annotatedByDataset = comparisonPerfData.map((dataset, index) => {
            // L1 pressure, allocation failures and DRAM fallbacks come from the active profiler
            // report only — never attribute them to comparison datasets (op-id sync and buffer
            // lookups are keyed to the active report).
            const comparisonTypedRows = enrichRowData(dataset, opIdsMap, null);
            const datasetMaxCores = resolveMaxCores(comparisonDeviceMetas[index], comparisonTypedRows);
            maxCoresByDataset.push(datasetMaxCores);

            return annotatePerfHeuristicFlags(comparisonTypedRows, datasetMaxCores);
        });

        return { enrichedComparisonData: annotatedByDataset, comparisonMaxCores: maxCoresByDataset };
    }, [comparisonPerfData, opIdsMap, comparisonDeviceMetas]);

    const selectedOpCodeSet = useMemo(
        () => new Set(selectedOpCodes.map((selected) => selected.opCode)),
        [selectedOpCodes],
    );

    const filteredEnrichedData = useMemo(() => {
        if (opCodeOptions.length === 0) {
            return enrichedData;
        }

        if (selectedOpCodes.length === 0) {
            if (!hasUserChangedOpCodeFilter) {
                return enrichedData;
            }

            return [];
        }

        return enrichedData.filter((row) => row.raw_op_code !== undefined && selectedOpCodeSet.has(row.raw_op_code));
    }, [enrichedData, hasUserChangedOpCodeFilter, opCodeOptions.length, selectedOpCodes.length, selectedOpCodeSet]);

    const filteredEnrichedComparisonData = useMemo(() => {
        if (opCodeOptions.length === 0) {
            return enrichedComparisonData;
        }

        if (selectedOpCodes.length === 0) {
            if (!hasUserChangedOpCodeFilter) {
                return enrichedComparisonData;
            }

            return enrichedComparisonData.map(() => []);
        }

        return enrichedComparisonData.map((dataset) =>
            dataset.filter((row) => row.raw_op_code !== undefined && selectedOpCodeSet.has(row.raw_op_code)),
        );
    }, [
        enrichedComparisonData,
        hasUserChangedOpCodeFilter,
        opCodeOptions.length,
        selectedOpCodes.length,
        selectedOpCodeSet,
    ]);
    const enrichedStackedData = useMemo(() => (stackedData ? enrichStackedRowData(stackedData) : []), [stackedData]);
    const enrichedComparisonStackedData = useMemo(
        () => comparisonStackedData?.map((dataset) => enrichStackedRowData(dataset)) || [],
        [comparisonStackedData],
    );

    useEffect(() => {
        const nextPath = activePerformanceReport?.path ?? null;
        const previousPath = previousReportPathRef.current;

        if (previousPath === undefined) {
            previousReportPathRef.current = nextPath;
            return;
        }

        if (previousPath === nextPath) {
            return;
        }

        previousReportPathRef.current = nextPath;
        resetPerfTableSessionState();
    }, [activePerformanceReport?.path, resetPerfTableSessionState]);

    // One pass, so the list is written once: two effects writing it from the same render
    // would leave the active report as its own comparison for a commit.
    // - The active report leaves the comparisons when the user switches to one of them.
    // - Comparisons are read beside the active report, so after a switch to a report in
    //   another directory they would be read from there: drop them all, even any whose
    //   name that directory reuses, and drop any its listing no longer holds. Only a
    //   current listing decides this, so a loading or failed one keeps the user's picks;
    //   one that could not list its directory still says which directory it is.
    useEffect(() => {
        if (!comparisonReportList) {
            return;
        }

        let keptReports = comparisonReportList.filter((reportId) => reportId !== activeReportFolderName);

        if (currentComparisonCandidates) {
            const isPickedElsewhere =
                comparisonDirectory !== null && comparisonDirectory !== currentComparisonCandidates.directory;
            const listedReports = currentComparisonCandidates.reports;

            if (isPickedElsewhere) {
                keptReports = [];
            } else if (listedReports) {
                const candidateIds = new Set(listedReports.map(getFolderReportId));

                keptReports = keptReports.filter((reportId) => candidateIds.has(reportId));
            }
        }

        if (keptReports.length !== comparisonReportList.length) {
            setComparisonReportList(keptReports.length === 0 ? null : keptReports);
        }
    }, [
        comparisonReportList,
        activeReportFolderName,
        currentComparisonCandidates,
        comparisonDirectory,
        setComparisonReportList,
    ]);

    // If a comparison report is selected, clear the selected range as we don't currently support ranges for comparison
    useEffect(() => {
        if (comparisonReportList && perfRange) {
            setSelectedRange([perfRange[0], perfRange[1]]);
        }
    }, [comparisonReportList, setSelectedRange, perfRange]);

    useEffect(() => {
        if (appliedOpCodeOptionsKey === null || opCodeOptionsKey !== appliedOpCodeOptionsKey) {
            // Has sufficient guard conditions
            // eslint-disable-next-line react-hooks/set-state-in-effect
            setAppliedOpCodeOptionsKey(opCodeOptionsKey);
            setHasUserChangedOpCodeFilter(false);
            setSelectedOpCodes(opCodeOptions);
        }
    }, [appliedOpCodeOptionsKey, opCodeOptionsKey, opCodeOptions]);

    if (perfDataError?.status === HttpStatusCode.UnprocessableEntity) {
        return (
            <>
                <h2>Unable to load performance data</h2>
                <p>
                    Data format is not supported, try using{' '}
                    <a href='https://github.com/tenstorrent/ttnn-visualizer/releases/tag/v0.49.0'>
                        TT-NN Visualizer v0.49.0
                    </a>{' '}
                    or earlier, or regenerate performance report using a newer version of{' '}
                    <a href='https://github.com/tenstorrent/tt-metal/'>TT-Metal</a>.
                </p>

                <code className='formatted-code'>{getResponseError(perfDataError)}</code>
            </>
        );
    }

    return (
        <div className='performance data-padding'>
            <Helmet title='Performance' />

            <h1 className='page-title'>Performance analysis</h1>

            {!shouldDisableComparison &&
                (folderList ? (
                    <div className='comparison-selectors'>
                        {folderList &&
                            reportSelectors?.map((_, index) => (
                                <ComparisonReportSelector
                                    className='report-selector'
                                    key={`${index}-comparison-report-selector`}
                                    folderList={folderList}
                                    directory={comparisonCandidates?.directory ?? null}
                                    reportIndex={index}
                                    label={index === 0 ? <h2 className='label'>Compare</h2> : null}
                                    subLabel={index === 0 ? 'Select from performance reports to compare' : ''}
                                />
                            ))}
                    </div>
                ) : (
                    <LoadingSpinner />
                ))}

            {reportsShownWhole.length > 0 && (
                <Callout
                    className='performance-notice'
                    data-testid={TEST_IDS.PERF_SIGNPOST_RANGE_IGNORED}
                    intent={Intent.WARNING}
                    title={SIGNPOST_RANGE_IGNORED_TITLE}
                    role='status'
                    compact
                >
                    <ul>
                        {reportsShownWhole.map((reportName) => (
                            <li key={reportName}>
                                {reportName} {SIGNPOST_RANGE_IGNORED_REASON}
                            </li>
                        ))}
                    </ul>
                </Callout>
            )}

            {/* Each comparison report that could not be read, named. A likely cause is a
                signpost range it does not hold, since comparisons are read with the active
                report's range. */}
            {(comparisonFailures?.length ?? 0) > 0 && (
                <Callout
                    className='performance-notice'
                    data-testid={TEST_IDS.PERF_COMPARISON_ERROR}
                    intent={Intent.DANGER}
                    title={COMPARISON_LOAD_FAILED_TITLE}
                    role='alert'
                    compact
                >
                    <ul>
                        {comparisonFailures.map((failure) => (
                            <li key={failure.message}>{getResponseError(failure, PERFORMANCE_LOAD_FAILED)}</li>
                        ))}
                    </ul>
                </Callout>
            )}

            <Tabs
                id='performance-tabs'
                selectedTabId={selectedTabId}
                onChange={setSelectedTabId}
                renderActiveTabPanelOnly
                size={Size.LARGE}
            >
                <Tab
                    id={INITIAL_TAB_ID}
                    title='Table'
                    icon={IconNames.TH}
                    panel={
                        <PerformanceReport
                            data={enrichedData}
                            comparisonData={enrichedComparisonData}
                            stackedData={enrichedStackedData}
                            comparisonStackedData={enrichedComparisonStackedData}
                            signposts={data?.signposts}
                            hasL1PressureData={hasL1PressureData}
                            isLoading={isTableLoading}
                            isAwaitingRows={isAwaitingRows}
                            isComparisonLoading={isLoadingComparison}
                            comparisonPending={comparisonPending}
                            maxCores={maxCores}
                            comparisonMaxCores={comparisonMaxCores}
                            allocationFailureListings={allocationFailureListings}
                            hasHardwareCounters={hasHardwareCounters}
                            hasActiveReportCounters={hasActiveReportCounters}
                            isActiveReportMultiDevice={isActiveReportMultiDevice}
                            hasLinkedOperations={perfTableOpIdsMap.length > 0}
                        />
                    }
                />

                <Tab
                    id={PerfTabIds.CHARTS}
                    title='Charts'
                    icon={IconNames.TIMELINE_AREA_CHART}
                    panel={
                        <div className='chart-tab'>
                            <h3 className='title'>Performance charts</h3>

                            {perfData ? (
                                <PerformanceChartsTab
                                    filteredPerfData={filteredEnrichedData}
                                    filteredComparisonData={filteredEnrichedComparisonData}
                                    enrichedData={enrichedData}
                                    enrichedComparisonData={enrichedComparisonData}
                                    selectedOpCodes={selectedOpCodes}
                                    opCodeOptions={opCodeOptions}
                                    updateOpCodes={setSelectedOpCodesFromUser}
                                />
                            ) : null}
                        </div>
                    }
                />
            </Tabs>
        </div>
    );
}

const enrichStackedRowData = (rows: StackedPerfRow[]): TypedStackedPerfRow[] =>
    rows.map((row) => ({
        ...row,
        [StackedColumnKeys.Percent]: row[StackedColumnKeys.Percent] ? parseFloat(row[StackedColumnKeys.Percent]) : null,
        [StackedColumnKeys.Device]: row[StackedColumnKeys.Device] ? parseInt(row[StackedColumnKeys.Device], 10) : null,
        [StackedColumnKeys.DeviceTimeSumUs]: row[StackedColumnKeys.DeviceTimeSumUs]
            ? parseFloat(row[StackedColumnKeys.DeviceTimeSumUs])
            : null,
        [StackedColumnKeys.OpsCount]: row[StackedColumnKeys.OpsCount]
            ? parseFloat(row[StackedColumnKeys.OpsCount])
            : null,
        [StackedColumnKeys.FlopsMin]: row[StackedColumnKeys.FlopsMin]
            ? parseFloat(row[StackedColumnKeys.FlopsMin])
            : null,
        [StackedColumnKeys.FlopsMax]: row[StackedColumnKeys.FlopsMax]
            ? parseFloat(row[StackedColumnKeys.FlopsMax])
            : null,
        [StackedColumnKeys.FlopsMean]: row[StackedColumnKeys.FlopsMean]
            ? parseFloat(row[StackedColumnKeys.FlopsMean])
            : null,
        [StackedColumnKeys.FlopsStd]: row[StackedColumnKeys.FlopsStd]
            ? parseFloat(row[StackedColumnKeys.FlopsStd])
            : null,
        [StackedColumnKeys.FlopsWeightedMean]: row[StackedColumnKeys.FlopsWeightedMean]
            ? parseFloat(row[StackedColumnKeys.FlopsWeightedMean])
            : null,
    }));
