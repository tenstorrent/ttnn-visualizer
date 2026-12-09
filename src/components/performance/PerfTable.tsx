// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Button, ButtonVariant, Icon, Intent, Size, Tooltip } from '@blueprintjs/core';
import { IconName, IconNames } from '@blueprintjs/icons';
import classNames from 'classnames';
import { useAtomValue, useSetAtom } from 'jotai';
import { useAtomCallback } from 'jotai/utils';
import { Range, VirtualItem, defaultRangeExtractor, useVirtualizer } from '@tanstack/react-virtual';
import { FocusEvent, ReactNode, memo, useCallback, useEffect, useMemo, useState } from 'react';
import { useNavigate } from 'react-router';
import 'styles/components/PerfReport.scss';
import { OpType, PATTERN_COUNT, PERF_TABLE_OVERSCAN } from '../../definitions/Performance';
import {
    ColumnDefinition,
    ColumnKeys,
    NO_LINKED_OPERATION_TEXT,
    PerfTableFilters,
    RepeatCacheOutcome,
    comparisonKeys,
} from '../../definitions/PerfTable';
import { TypedPerfTableRow } from '../../model/PerfTable';
import ROUTES from '../../definitions/Routes';
import { TEST_IDS } from '../../definitions/TestIds';
import isValidNumber from '../../functions/isValidNumber';
import { getRepeatCacheOutcome } from '../../functions/enrichPerfRowData';
import { formatPercentage, formatSize } from '../../functions/math';
import { formatCell, isHostOp } from '../../functions/perfFunctions';
import { getEligiblePerfColumns, getFooterColumns, getVisiblePerfColumns } from '../../functions/perfTableColumns';
import { getHardwareCounterKeys } from '../../functions/hardwareCounters';
import { isMissingPerfRow } from '../../functions/normalisePerformanceData';
import {
    HARDWARE_COUNTER_TRIGGER_TITLE,
    HardwareCounterDeviceScope,
    getHardwareCounterDeviceScope,
} from '../../definitions/HardwareCounters';
import { useGetNPEManifest, useOpToPerfIdFiltered } from '../../hooks/useAPI';
import useOperationLabels from '../../hooks/useOperationLabels';
import { OperationLabelSource } from '../../functions/stackTraceSource';
import useSortTable from '../../hooks/useSortTable';
import useLockedColumnWidths from '../../hooks/useLockedColumnWidths';
import { hiddenPerfTableColumnsAtom, hideHostOpsAtom, mergeDevicesAtom, selectedPerfRowIdAtom } from '../../store/app';
import PerfBoundAnalysisCoverage from './PerfBoundAnalysisCoverage';
import PerfOpCategoryBreakdown from './PerfOpCategoryBreakdown';
import PerfDeviceArchitecture from './PerfDeviceArchitecture';
import PerfMultiDeviceNotice from './PerfMultiDeviceNotice';
import PerfTableFrame from './PerfTableFrame';
import PerfTableSkeleton from './PerfTableSkeleton';
import SortableHeaderLabel from './SortableHeaderLabel';
import PerfTensorDrawer from './PerfTensorDrawer';
import PerfTableToolbar from './PerfTableToolbar';
import HardwareCounterPopover from '../HardwareCounterPopover';
import { recordDrilldownOpened } from '../../functions/surfaceEvents';
import { DrilldownTarget } from '../../definitions/EventLogEvent';

interface PerformanceTableProps {
    data: TypedPerfTableRow[];
    comparisonData?: TypedPerfTableRow[][];
    filters: PerfTableFilters;
    provideMatmulAdvice: boolean;
    hiliteHighDispatch: boolean;
    /** On-disk folder of the report these rows came from; addresses the device-meta fetch. */
    reportFolderName: string | null;
    maxCores: number;
    hasL1PressureData?: boolean;
    showHardwareCounters?: boolean;
    isLoading?: boolean;
    // Identifies which comparison dataset holds the active profiler report's rows. The
    // tensor-drawer and Counters triggers only render on those rows, since op-id sync from
    // `useOpToPerfIdFiltered()`, the drawer's operation read and the counters read are all keyed
    // to the active report. When `null` (default), `data` is the active report
    // and triggers render on the primary rows.
    activeReportComparisonIndex?: number | null;
    /** Whether the active report has hardware counters, which its rows' Counters triggers open. */
    hasActiveReportCounters?: boolean;
    /** Whether the active report has several devices, whose rows the counters then name. */
    isActiveReportMultiDevice?: boolean;
}

const NO_HARDWARE_COUNTER_KEYS: ReadonlySet<ColumnKeys> = new Set();
const TRIGGERS_HEADER = 'Tensor details';
const TRIGGERS_HEADER_WITH_COUNTERS = 'Tensor details and hardware counters';

const PerformanceTable = ({
    data,
    comparisonData,
    filters,
    provideMatmulAdvice,
    hiliteHighDispatch,
    reportFolderName,
    maxCores,
    hasL1PressureData = false,
    showHardwareCounters = false,
    isLoading = false,
    activeReportComparisonIndex = null,
    hasActiveReportCounters = false,
    isActiveReportMultiDevice = false,
}: PerformanceTableProps) => {
    const hideHostOps = useAtomValue(hideHostOpsAtom);
    const hiddenColumns = useAtomValue(hiddenPerfTableColumnsAtom);
    const mergeDevices = useAtomValue(mergeDevicesAtom);
    const selectedPerfRowId = useAtomValue(selectedPerfRowIdAtom);
    const setSelectedPerfRowId = useSetAtom(selectedPerfRowIdAtom);

    const { sortTableFields, changeSorting, sortingColumn, sortDirection } = useSortTable(null);
    const opIdsMap = useOpToPerfIdFiltered();
    // The OP column's tooltips label an op by its id, name and call site, all in its summary.
    const operationLabels = useOperationLabels();
    const { data: npeManifest, error: npeManifestError } = useGetNPEManifest();
    const navigate = useNavigate();

    // Comparison sub-rows are paired with primary rows by index, so they take the primary report's
    // sort order rather than sorting on their own values: sorted separately, a column whose value
    // differs between reports (category, device time) would pair unrelated operations.
    const { tableFields, sortedSourceIndices } = useMemo(() => {
        const rows = data ?? [];
        // Still some awkward casting here
        const sortedRows: TypedPerfTableRow[] = [...sortTableFields(rows as [])];

        // Unsorted, the order is already the source order; skip the lookup.
        if (sortedRows.every((row, index) => row === rows[index])) {
            return { tableFields: sortedRows, sortedSourceIndices: null };
        }

        const sourceIndexByRow = new Map<TypedPerfTableRow, number>(rows.map((row, index) => [row, index]));

        // sortTableFields reorders the same row objects, so every lookup succeeds.
        return { tableFields: sortedRows, sortedSourceIndices: sortedRows.map((row) => sourceIndexByRow.get(row)!) };
    }, [data, sortTableFields]);

    // Kept apart from the sort so a new comparisonData reference does not re-sort the primary rows.
    // A comparison report shorter than the primary one leaves gaps, which render as empty sub-rows.
    const comparisonDataTableFields = useMemo<(TypedPerfTableRow | undefined)[][]>(
        () =>
            comparisonData?.map((dataset) =>
                sortedSourceIndices ? sortedSourceIndices.map((index) => dataset[index]) : dataset,
            ) ?? [],
        [comparisonData, sortedSourceIndices],
    );

    // L1 pressure is a per-TTNN-op snapshot, so it renders only on the first device-op row of each
    // op. Derive that "first" row from the current display order (`tableFields`, post-sort) rather
    // than source order, so the value always lands on the topmost visible row of its op group —
    // matching what the user sees under any sort instead of an arbitrary execution-order row.
    const firstRowOfOpRun = useMemo<Set<TypedPerfTableRow>>(() => {
        const seenOps = new Set<number>();
        const firstRows = new Set<TypedPerfTableRow>();

        for (const row of tableFields) {
            if (row.op !== undefined && !seenOps.has(row.op)) {
                seenOps.add(row.op);
                firstRows.add(row);
            }
        }

        return firstRows;
    }, [tableFields]);

    // Read from the source datasets: the index-aligned comparison lists can hold gaps where a
    // comparison report is shorter than the primary one, and order does not matter here.
    const rowsForColumnEligibility = useMemo(
        () => [...(data ?? []), ...(comparisonData?.flat() ?? [])],
        [data, comparisonData],
    );

    const hardwareCounterKeys = useMemo(
        () => (showHardwareCounters ? getHardwareCounterKeys(rowsForColumnEligibility) : NO_HARDWARE_COUNTER_KEYS),
        [showHardwareCounters, rowsForColumnEligibility],
    );

    const eligibleColumns = useMemo(
        () =>
            getEligiblePerfColumns({
                hasOpIds: opIdsMap.length > 0,
                hasL1PressureData,
                hiliteHighDispatch,
                hasNpe: Boolean(npeManifest && npeManifest.length > 0),
                hasSubDeviceIds: rowsForColumnEligibility.some(
                    (row) => row.sub_device_id != null && row.sub_device_id !== '',
                ),
                hasMultipleAvailableCoreBudgets:
                    new Set(rowsForColumnEligibility.map((row) => row.available_cores).filter((value) => value != null))
                        .size > 1,
                hardwareCounterKeys,
            }),
        [
            opIdsMap.length,
            hasL1PressureData,
            hiliteHighDispatch,
            npeManifest,
            rowsForColumnEligibility,
            hardwareCounterKeys,
        ],
    );

    const nextVisibleColumns = useMemo(
        () => getVisiblePerfColumns(eligibleColumns, hiddenColumns),
        [eligibleColumns, hiddenColumns],
    );
    // The eligible columns are rebuilt whenever the rows change, but a column's definition
    // follows from its key: keeping the list while the keys hold spares every memoised row a
    // re-render on a range or filter change.
    const visibleColumnsKey = nextVisibleColumns.map((column) => column.key).join('|');
    // eslint-disable-next-line react-hooks/exhaustive-deps -- keyed on the column keys on purpose
    const visibleColumns = useMemo(() => nextVisibleColumns, [visibleColumnsKey]);

    const footerColumns = useMemo(() => getFooterColumns(visibleColumns), [visibleColumns]);

    const footerTotals = useMemo(() => computeFooterTotals(data, hideHostOps), [data, hideHostOps]);

    const isReportsSynced = opIdsMap.length > 0;
    const isPrimaryActiveReport = activeReportComparisonIndex === null;
    const activeReportRows = useMemo<TypedPerfTableRow[]>(
        () => (isPrimaryActiveReport ? tableFields : (comparisonData?.[activeReportComparisonIndex] ?? [])),
        [isPrimaryActiveReport, tableFields, comparisonData, activeReportComparisonIndex],
    );
    const canShowTensorDrawer = isReportsSynced && activeReportRows.length > 0;
    // Null gives the active report's rows no Counters trigger.
    const countersScope = hasActiveReportCounters
        ? getHardwareCounterDeviceScope({ isMultiDevice: isActiveReportMultiDevice, mergeDevices })
        : null;

    useEffect(() => {
        if (!canShowTensorDrawer) {
            setSelectedPerfRowId(null);
            return;
        }

        // Drop the selection when filters/range no longer include the row
        if (selectedPerfRowId !== null && !activeReportRows.some((row) => row.id === selectedPerfRowId)) {
            setSelectedPerfRowId(null);
        }
    }, [canShowTensorDrawer, activeReportRows, selectedPerfRowId, setSelectedPerfRowId]);

    // Reads the selection at call time, so the handler stays stable for the memoised rows.
    const selectRow = useAtomCallback(
        useCallback((get, set, row: TypedPerfTableRow) => {
            // The selected row's drawer is already open, so a re-click opens nothing.
            if (row.id !== get(selectedPerfRowIdAtom)) {
                recordDrilldownOpened(DrilldownTarget.TENSOR_DETAILS);
            }

            set(selectedPerfRowIdAtom, row.id);
        }, []),
    );

    const openNpeTimeline = useCallback((file: string) => navigate(`${ROUTES.NPE}/${file}`), [navigate]);

    const npeFileByCallCount = useMemo<ReadonlyMap<number, string> | null>(() => {
        if (!npeManifest?.length) {
            return null;
        }

        const fileByCallCount = new Map<number, string>();

        // The first entry wins a repeated call count, as a search of the manifest would find it.
        for (const entry of npeManifest) {
            if (!fileByCallCount.has(entry.global_call_count)) {
                fileByCallCount.set(entry.global_call_count, entry.file);
            }
        }

        return fileByCallCount;
    }, [npeManifest]);

    const displayItems = useMemo(
        () => buildDisplayItems(tableFields, comparisonDataTableFields, provideMatmulAdvice, firstRowOfOpRun),
        [tableFields, comparisonDataTableFields, provideMatmulAdvice, firstRowOfOpRun],
    );

    // State, not a ref: the body's virtualiser reads the box, and only a re-render hands it a new one.
    const [scrollBox, setScrollBox] = useState<HTMLDivElement | null>(null);

    const layoutKey = [
        reportFolderName,
        comparisonData?.length ?? 0,
        ...visibleColumns.map((column) => column.key),
    ].join('|');

    const renderTable = () => {
        if (isLoading) {
            return (
                <PerfTableSkeleton
                    headers={visibleColumns.map((column) => column.name)}
                    hasLeadingColumn
                />
            );
        }

        if (!data?.length) {
            return (
                <p>
                    <em>No data to display</em>
                </p>
            );
        }

        return (
            <PerfTableFrame
                scrollResetKey={tableFields}
                onScrollBoxChange={setScrollBox}
                // Only a window of rows is in the DOM, so the table states its full size.
                aria-rowcount={displayItems.length + HEADER_AND_FOOTER_ROW_COUNT}
            >
                {/* Sized by useLockedColumnWidths once the first rows have rendered. */}
                <colgroup>
                    <col />
                    {visibleColumns.map((column) => (
                        <col key={column.key} />
                    ))}
                </colgroup>
                <thead className='table-header'>
                    <tr aria-rowindex={1}>
                        <th
                            className='cell-header'
                            aria-label={hasActiveReportCounters ? TRIGGERS_HEADER_WITH_COUNTERS : TRIGGERS_HEADER}
                        />
                        {visibleColumns.map((h) => {
                            return (
                                <th
                                    key={h.key}
                                    className='cell-header'
                                >
                                    <SortableHeaderLabel
                                        columnKey={h.key}
                                        label={h.name}
                                        sortable={h.sortable}
                                        sortingColumn={sortingColumn}
                                        sortDirection={sortDirection}
                                        onSort={changeSorting}
                                    />

                                    {/* TODO: May want this in the near future */}
                                    {/* {h?.filterable && (
                                                <div className='column-filter'>
                                                    <InputGroup
                                                        asyncControl
                                                        size={Size.SMALL}
                                                        onValueChange={(value) => updateColumnFilter(h.key, value)}
                                                        placeholder='Filter...'
                                                        value={filters?.[h.key]}
                                                    />
                                                </div>
                                            )} */}
                                </th>
                            );
                        })}
                    </tr>
                </thead>

                <PerfVirtualTableBody
                    scrollBox={scrollBox}
                    displayItems={displayItems}
                    layoutKey={layoutKey}
                    visibleColumns={visibleColumns}
                    selectedPerfRowId={selectedPerfRowId}
                    activeReportComparisonIndex={activeReportComparisonIndex}
                    isReportsSynced={isReportsSynced}
                    countersScope={countersScope}
                    operationLabels={operationLabels}
                    filters={filters}
                    npeFileByCallCount={npeFileByCallCount}
                    onSelectRow={selectRow}
                    onOpenNpe={openNpeTimeline}
                />

                <tfoot className='table-footer'>
                    <tr aria-rowindex={displayItems.length + HEADER_AND_FOOTER_ROW_COUNT}>
                        <td />
                        {footerColumns.length > 0 &&
                            data?.length > 0 &&
                            footerColumns
                                .filter((header) => header?.footerSpan !== 0)
                                .map((header) => (
                                    <td
                                        key={header.key}
                                        className={classNames({
                                            'pre-wrap':
                                                header.key === ColumnKeys.OpCode || header.key === ColumnKeys.CacheHit,
                                        })}
                                        colSpan={header.footerSpan ?? undefined}
                                    >
                                        {footerTotals[header.key] ?? ''}
                                    </td>
                                ))}
                    </tr>
                </tfoot>
            </PerfTableFrame>
        );
    };

    return (
        <>
            {npeManifestError && (
                <div className='error-message'>
                    <Icon
                        icon={IconNames.ERROR}
                        size={20}
                        intent={Intent.WARNING}
                    />
                    <p>Invalid NPE manifest: {npeManifestError.message}</p>
                </div>
            )}

            <PerfDeviceArchitecture
                reportFolderName={reportFolderName}
                maxCores={maxCores}
            />

            {mergeDevices && <PerfMultiDeviceNotice />}

            <PerfBoundAnalysisCoverage rows={data} />

            <PerfOpCategoryBreakdown rows={data} />

            <PerfTableToolbar eligibleColumns={eligibleColumns} />

            {renderTable()}

            {canShowTensorDrawer && <PerfTensorDrawer rows={activeReportRows} />}
        </>
    );
};

enum PerfDisplayItemKind {
    PRIMARY = 'primary',
    COMPARISON = 'comparison',
    ADVICE = 'advice',
}

type PerfDisplayItem =
    | { kind: PerfDisplayItemKind.PRIMARY; key: string; row: TypedPerfTableRow; isFirstOfOpRun: boolean }
    | {
          kind: PerfDisplayItemKind.COMPARISON;
          key: string;
          subRow: TypedPerfTableRow | undefined;
          datasetIndex: number;
      }
    | { kind: PerfDisplayItemKind.ADVICE; key: string; row: TypedPerfTableRow };

// The header and footer rows around the items, which `aria-rowcount` counts with them.
const HEADER_AND_FOOTER_ROW_COUNT = 2;
// `aria-rowindex` counts from 1, and the header row takes 1.
const FIRST_ITEM_ROW_INDEX = 2;

// First guesses only: every rendered row is measured, since flag chips and pre-wrap cells wrap.
const ESTIMATED_ROW_HEIGHT: Record<PerfDisplayItemKind, number> = {
    [PerfDisplayItemKind.PRIMARY]: 34,
    [PerfDisplayItemKind.COMPARISON]: 21,
    [PerfDisplayItemKind.ADVICE]: 60,
};

// One item per rendered `<tr>`, so each can be measured on its own: a primary row, its
// comparison sub-rows, then its advice row. Ids key the rows where they are unique, so a
// range change keeps the rows it did not move; normalisation placeholders can share an id or
// have none, and fall back to their position.
const buildDisplayItems = (
    tableFields: TypedPerfTableRow[],
    comparisonDataTableFields: (TypedPerfTableRow | undefined)[][],
    provideMatmulAdvice: boolean,
    firstRowOfOpRun: Set<TypedPerfTableRow>,
): PerfDisplayItem[] => {
    const items: PerfDisplayItem[] = [];
    const usedIds = new Set<number>();

    tableFields.forEach((row, index) => {
        const isUniqueId = row.id !== null && !usedIds.has(row.id);
        const rowKey = isUniqueId ? `row-${row.id}` : `position-${index}`;

        if (row.id !== null) {
            usedIds.add(row.id);
        }

        items.push({
            kind: PerfDisplayItemKind.PRIMARY,
            key: rowKey,
            row,
            isFirstOfOpRun: row.op === undefined || firstRowOfOpRun.has(row),
        });

        comparisonDataTableFields.forEach((dataset, datasetIndex) => {
            const subRow = dataset[index];

            items.push({
                kind: PerfDisplayItemKind.COMPARISON,
                // Sub-rows pair with primary rows by position, so a rebuilt report can put another op here: a new item.
                key: `${rowKey}-comparison-${datasetIndex}-${subRow?.id ?? 'none'}`,
                subRow,
                datasetIndex,
            });
        });

        if (provideMatmulAdvice && row.op_code.includes('Matmul')) {
            items.push({ kind: PerfDisplayItemKind.ADVICE, key: `${rowKey}-advice`, row });
        }
    });

    return items;
};

interface PerfVirtualTableBodyProps {
    scrollBox: HTMLDivElement | null;
    displayItems: PerfDisplayItem[];
    /** Changes when the columns or the report change, which takes new column widths. */
    layoutKey: string;
    visibleColumns: ColumnDefinition[];
    selectedPerfRowId: number | null;
    activeReportComparisonIndex: number | null;
    isReportsSynced: boolean;
    countersScope: HardwareCounterDeviceScope | null;
    operationLabels: ReadonlyMap<number, OperationLabelSource> | undefined;
    filters: PerfTableFilters;
    npeFileByCallCount: ReadonlyMap<number, string> | null;
    onSelectRow: (row: TypedPerfTableRow) => void;
    onOpenNpe: (file: string) => void;
}

// Holds the virtualiser apart from the table: it re-renders whenever the window of rows moves,
// which would otherwise re-render the header, footer and every panel beside the table.
function PerfVirtualTableBodyInner({
    scrollBox,
    displayItems,
    layoutKey,
    visibleColumns,
    selectedPerfRowId,
    activeReportComparisonIndex,
    isReportsSynced,
    countersScope,
    operationLabels,
    filters,
    npeFileByCallCount,
    onSelectRow,
    onOpenNpe,
}: PerfVirtualTableBodyProps) {
    const isPrimaryActiveReport = activeReportComparisonIndex === null;
    // One more than the visible columns, for the column of row triggers.
    const columnCount = visibleColumns.length + 1;

    // The row holding keyboard focus, by key so it follows its row through a sort or filter.
    const [focusedItemKey, setFocusedItemKey] = useState<string | null>(null);
    const indexByItemKey = useMemo(() => new Map(displayItems.map((item, index) => [item.key, index])), [displayItems]);
    const focusedItemIndex = focusedItemKey === null ? undefined : indexByItemKey.get(focusedItemKey);

    // The row whose Counters popover is open: its panel takes focus into a portal, outside the row.
    const [openCountersItemKey, setOpenCountersItemKey] = useState<string | null>(null);
    const openCountersItemIndex = openCountersItemKey === null ? undefined : indexByItemKey.get(openCountersItemKey);

    // A row filtered out or re-keyed unmounts its popover without closing it, so it must not stay pinned if it returns.
    if (openCountersItemKey !== null && openCountersItemIndex === undefined) {
        setOpenCountersItemKey(null);
    }

    const handleCountersOpenChange = useCallback((itemKey: string, isOpen: boolean) => {
        setOpenCountersItemKey((current) => {
            if (isOpen) {
                return itemKey;
            }

            return current === itemKey ? null : current;
        });
    }, []);

    // Keeps the focused row and the open popover's row mounted out of view: unmounting drops focus to `body`.
    const rangeExtractor = useCallback(
        (range: Range) => {
            const indexes = defaultRangeExtractor(range);
            const pinnedIndexes = [focusedItemIndex, openCountersItemIndex].filter(
                (index): index is number => index !== undefined && !indexes.includes(index),
            );

            if (pinnedIndexes.length === 0) {
                return indexes;
            }

            return [...new Set([...indexes, ...pinnedIndexes])].sort((a, b) => a - b);
        },
        [focusedItemIndex, openCountersItemIndex],
    );

    const handleFocus = useCallback((event: FocusEvent<HTMLTableSectionElement>) => {
        const rowElement = (event.target as Element).closest<HTMLTableRowElement>('tr[data-index]');

        setFocusedItemKey(rowElement ? (rowElement.dataset.itemKey ?? null) : null);
    }, []);

    const handleBlur = useCallback((event: FocusEvent<HTMLTableSectionElement>) => {
        // Focus moving to another row is handled by its own focus event.
        if (!event.currentTarget.contains(event.relatedTarget as Node | null)) {
            setFocusedItemKey(null);
        }
    }, []);

    // Stable per item list: the virtualiser re-derives every item's measurement when these change.
    const estimateSize = useCallback((index: number) => ESTIMATED_ROW_HEIGHT[displayItems[index].kind], [displayItems]);
    const getItemKey = useCallback((index: number) => displayItems[index].key, [displayItems]);

    // TanStack Virtual's returned methods are not memoisable by the React compiler, a known
    // limitation; `measureElement` is still a stable instance method, which the memoised rows rely on.
    // eslint-disable-next-line react-hooks/incompatible-library
    const virtualizer = useVirtualizer<HTMLDivElement, HTMLTableRowElement>({
        count: displayItems.length,
        getScrollElement: () => scrollBox,
        estimateSize,
        getItemKey,
        overscan: PERF_TABLE_OVERSCAN,
        rangeExtractor,
    });

    const renderedItems = virtualizer.getVirtualItems();
    useLockedColumnWidths({
        scrollBox,
        layoutKey,
        // Before the virtualiser has a measured viewport it mounts almost no rows.
        isReady: (virtualizer.scrollRect?.height ?? 0) > 0 && renderedItems.length > 0,
        contentDeps: [displayItems, operationLabels, npeFileByCallCount, filters, countersScope],
    });

    const renderDisplayItem = (virtualItem: VirtualItem) => {
        const item = displayItems[virtualItem.index];

        if (item.kind === PerfDisplayItemKind.PRIMARY) {
            return (
                <PerfPrimaryRow
                    key={item.key}
                    index={virtualItem.index}
                    itemKey={item.key}
                    measureRef={virtualizer.measureElement}
                    row={item.row}
                    isFirstOfOpRun={item.isFirstOfOpRun}
                    isSelected={isPrimaryActiveReport && item.row.id === selectedPerfRowId}
                    isActiveReportRow={isPrimaryActiveReport}
                    isReportsSynced={isReportsSynced}
                    countersScope={countersScope}
                    onSelectRow={onSelectRow}
                    onCountersOpenChange={handleCountersOpenChange}
                    visibleColumns={visibleColumns}
                    operationLabels={operationLabels}
                    filters={filters}
                    npeFileByCallCount={npeFileByCallCount}
                    onOpenNpe={onOpenNpe}
                />
            );
        }

        if (item.kind === PerfDisplayItemKind.COMPARISON) {
            const isActiveReportRow = item.datasetIndex === activeReportComparisonIndex;

            return (
                <PerfComparisonRow
                    key={item.key}
                    index={virtualItem.index}
                    itemKey={item.key}
                    measureRef={virtualizer.measureElement}
                    subRow={item.subRow}
                    datasetIndex={item.datasetIndex}
                    isSelected={isActiveReportRow && item.subRow?.id === selectedPerfRowId}
                    isActiveReportRow={isActiveReportRow}
                    isReportsSynced={isReportsSynced}
                    countersScope={countersScope}
                    onSelectRow={onSelectRow}
                    onCountersOpenChange={handleCountersOpenChange}
                    visibleColumns={visibleColumns}
                    operationLabels={operationLabels}
                    filters={filters}
                />
            );
        }

        return (
            <PerfAdviceRow
                key={item.key}
                index={virtualItem.index}
                itemKey={item.key}
                measureRef={virtualizer.measureElement}
                advice={item.row.advice}
                columnCount={columnCount}
            />
        );
    };

    // Spacers stand in for the rows outside the window, and for the gap a focused row out of view
    // leaves; a transform on `tbody` would carry the sticky header cells with it.
    const bodyRows: ReactNode[] = [];
    let renderedEnd = 0;

    for (const virtualItem of renderedItems) {
        if (virtualItem.start > renderedEnd) {
            bodyRows.push(
                <PerfSpacerRow
                    key={`spacer-before-${virtualItem.key}`}
                    height={virtualItem.start - renderedEnd}
                    columnCount={columnCount}
                />,
            );
        }

        bodyRows.push(renderDisplayItem(virtualItem));
        renderedEnd = virtualItem.end;
    }

    const paddingBottom = virtualizer.getTotalSize() - renderedEnd;

    if (paddingBottom > 0) {
        bodyRows.push(
            <PerfSpacerRow
                key='spacer-end'
                height={paddingBottom}
                columnCount={columnCount}
            />,
        );
    }

    return (
        <tbody
            onFocus={handleFocus}
            onBlur={handleBlur}
        >
            {bodyRows}
        </tbody>
    );
}

const PerfVirtualTableBody = memo(PerfVirtualTableBodyInner);

const getTensorDrawerStatus = (
    row: TypedPerfTableRow,
    isReportsSynced: boolean,
): { canOpen: boolean; reason: string } => {
    if (!isReportsSynced) {
        return { canOpen: false, reason: 'Load a synced memory report to see tensor details' };
    }

    if (isMissingPerfRow(row)) {
        return { canOpen: false, reason: 'No tensor data for missing operations' };
    }

    if (!isValidNumber(row.op)) {
        return { canOpen: false, reason: NO_LINKED_OPERATION_TEXT };
    }

    return { canOpen: true, reason: 'View input/output tensor details' };
};

interface PerfRowTriggerButtonProps {
    className: string;
    icon: IconName;
    /** Shown on hover and read as the button's description: why it is disabled, when it is. */
    description: string;
    isDisabled: boolean;
    label: string;
    testId: string;
    onClick?: () => void;
}

// A row trigger and its tooltip, which hovers on a span since a disabled button takes no pointer events.
const PerfRowTriggerButton = ({
    className,
    icon,
    description,
    isDisabled,
    label,
    testId,
    onClick,
}: PerfRowTriggerButtonProps) => (
    <Tooltip content={description}>
        <span className='perf-row-trigger-wrapper'>
            <Button
                className={className}
                disabled={isDisabled}
                icon={icon}
                intent={Intent.PRIMARY}
                variant={ButtonVariant.MINIMAL}
                size={Size.SMALL}
                aria-label={label}
                // The tooltip is hover-only, so screen readers get the same text as a description.
                aria-description={description}
                data-testid={testId}
                onClick={onClick}
            />
        </span>
    </Tooltip>
);

interface PerfTensorDrawerTriggerProps {
    row: TypedPerfTableRow;
    isReportsSynced: boolean;
    onSelectRow: (row: TypedPerfTableRow) => void;
}

const PerfTensorDrawerTrigger = ({ row, isReportsSynced, onSelectRow }: PerfTensorDrawerTriggerProps) => {
    if (row.op_type === OpType.SIGNPOST) {
        return null;
    }

    const status = getTensorDrawerStatus(row, isReportsSynced);

    return (
        <PerfRowTriggerButton
            className='perf-tensor-trigger'
            icon={IconNames.FLOW_LINEAR}
            description={status.reason}
            isDisabled={!status.canOpen}
            label={`View tensor details for ${row.raw_op_code}`}
            testId={TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON}
            onClick={() => onSelectRow(row)}
        />
    );
};

const HOST_OP_COUNTERS_REASON = 'No hardware counters: this operation runs on the host, with no device kernel to count';

// The op type is where tt-metal ran the op; the footer's host count uses tt-perf-report's HOST bound, given (torch) ops only.
const isHostOpType = (row: TypedPerfTableRow): boolean =>
    row.op_type === OpType.PYTHON_OP || row.op_type === OpType.CPU_OP;

interface PerfCountersTriggerProps {
    row: TypedPerfTableRow;
    itemKey: string;
    deviceScope: HardwareCounterDeviceScope;
    onOpenChange: (itemKey: string, isOpen: boolean) => void;
}

// Unlike the tensor drawer it needs no memory report, since the counters are read from the performance report alone.
const PerfCountersTrigger = ({ row, itemKey, deviceScope, onOpenChange }: PerfCountersTriggerProps) => {
    // A signpost marks a point in the run, a placeholder stands for no row at all, and a row without an id has none to read.
    if (row.op_type === OpType.SIGNPOST || isMissingPerfRow(row) || row.id === null) {
        return null;
    }

    const label = `Hardware counters for ${row.raw_op_code}`;

    // A host op runs no device kernel for tt-metal to count; any other op opens the panel, which says if it has none.
    if (isHostOpType(row)) {
        return (
            <PerfRowTriggerButton
                className='perf-counters-trigger'
                icon={IconNames.DASHBOARD}
                description={HOST_OP_COUNTERS_REASON}
                isDisabled
                label={label}
                testId={TEST_IDS.PERF_HARDWARE_COUNTER_TRIGGER}
            />
        );
    }

    // A native title, as in operation details: as the popover's child, a Tooltip would take aria-expanded off the button.
    return (
        <HardwareCounterPopover
            perfId={row.id}
            deviceScope={deviceScope}
            onOpenChange={(isOpen) => onOpenChange(itemKey, isOpen)}
        >
            <Button
                className='perf-counters-trigger'
                icon={IconNames.DASHBOARD}
                intent={Intent.PRIMARY}
                variant={ButtonVariant.MINIMAL}
                size={Size.SMALL}
                title={HARDWARE_COUNTER_TRIGGER_TITLE}
                aria-label={label}
                data-testid={TEST_IDS.PERF_HARDWARE_COUNTER_TRIGGER}
            />
        </HardwareCounterPopover>
    );
};

// What the table body gives every row for its leading cell.
interface PerfRowTriggerProps {
    // Only the active report's rows get triggers: the drawer and the counters read that report.
    isActiveReportRow: boolean;
    isReportsSynced: boolean;
    // Null when the active report has no counters to open.
    countersScope: HardwareCounterDeviceScope | null;
    onSelectRow: (row: TypedPerfTableRow) => void;
    onCountersOpenChange: (itemKey: string, isOpen: boolean) => void;
}

interface PerfRowTriggersCellProps extends PerfRowTriggerProps {
    // Undefined where a comparison report is shorter than the primary one.
    row: TypedPerfTableRow | undefined;
    itemKey: string;
}

// The leading cell of primary and comparison rows alike.
const PerfRowTriggersCell = ({
    row,
    itemKey,
    isActiveReportRow,
    isReportsSynced,
    countersScope,
    onSelectRow,
    onCountersOpenChange,
}: PerfRowTriggersCellProps) => (
    <td className='cell row-triggers'>
        {row && isActiveReportRow && (
            <>
                <PerfTensorDrawerTrigger
                    row={row}
                    isReportsSynced={isReportsSynced}
                    onSelectRow={onSelectRow}
                />
                {countersScope !== null && (
                    <PerfCountersTrigger
                        row={row}
                        itemKey={itemKey}
                        deviceScope={countersScope}
                        onOpenChange={onCountersOpenChange}
                    />
                )}
            </>
        )}
    </td>
);

const renderPrimaryCell = (
    row: TypedPerfTableRow,
    column: ColumnDefinition,
    operations: ReadonlyMap<number, OperationLabelSource> | undefined,
    highlight: string | null | undefined,
    isFirstOfOpRun: boolean,
    npeFileByCallCount: ReadonlyMap<number, string> | null,
    onOpenNpe: (file: string) => void,
) => {
    if (column.key !== ColumnKeys.GlobalCallCount) {
        return formatCell(row, column, operations, highlight, isFirstOfOpRun);
    }

    const value = parseInt(String(row[column.key]), 10) || -1; // apparently npe is using 0 as a default value as opposed to no value.
    const npeFile = npeFileByCallCount?.get(value);

    if (npeFile === undefined) {
        return null;
    }

    return (
        <Tooltip content={`Launch NPE timeline for ${row.raw_op_code}`}>
            <Button
                icon={IconNames.Random}
                onClick={() => onOpenNpe(npeFile)}
                variant={ButtonVariant.MINIMAL}
                className='graph-button'
                aria-label={`Launch NPE timeline for ${row.raw_op_code}`}
                data-testid={TEST_IDS.PERF_NPE_LINK}
            />
        </Tooltip>
    );
};

interface PerfVirtualRowProps {
    /** The row's position in the virtualiser's item list, read back by `measureRef`. */
    index: number;
    /** The item's key, read back to keep the row mounted while it holds focus. */
    itemKey: string;
    measureRef: (element: HTMLTableRowElement | null) => void;
}

interface PerfPrimaryRowProps extends PerfVirtualRowProps, PerfRowTriggerProps {
    row: TypedPerfTableRow;
    isFirstOfOpRun: boolean;
    isSelected: boolean;
    visibleColumns: ColumnDefinition[];
    operationLabels: ReadonlyMap<number, OperationLabelSource> | undefined;
    filters: PerfTableFilters;
    npeFileByCallCount: ReadonlyMap<number, string> | null;
    onOpenNpe: (file: string) => void;
}

function PerfPrimaryRowInner({
    index,
    itemKey,
    measureRef,
    row,
    isFirstOfOpRun,
    isSelected,
    visibleColumns,
    operationLabels,
    filters,
    npeFileByCallCount,
    onOpenNpe,
    ...triggerProps
}: PerfPrimaryRowProps) {
    return (
        <tr
            ref={measureRef}
            data-index={index}
            data-item-key={itemKey}
            aria-rowindex={index + FIRST_ITEM_ROW_INDEX}
            className={classNames({
                'missing-data': isMissingPerfRow(row),
                'signpost-op': row.op_type === OpType.SIGNPOST,
                'is-selected': isSelected,
            })}
        >
            <PerfRowTriggersCell
                row={row}
                itemKey={itemKey}
                {...triggerProps}
            />
            {visibleColumns.map((column) => (
                <td
                    key={column.key}
                    className={classNames('cell', {
                        'align-right': column.key === ColumnKeys.MathFidelity,
                    })}
                >
                    {renderPrimaryCell(
                        row,
                        column,
                        operationLabels,
                        filters?.[column.key],
                        isFirstOfOpRun,
                        npeFileByCallCount,
                        onOpenNpe,
                    )}
                </td>
            ))}
        </tr>
    );
}

const PerfPrimaryRow = memo(PerfPrimaryRowInner);

interface PerfComparisonRowProps extends PerfVirtualRowProps, PerfRowTriggerProps {
    subRow: TypedPerfTableRow | undefined;
    datasetIndex: number;
    isSelected: boolean;
    visibleColumns: ColumnDefinition[];
    operationLabels: ReadonlyMap<number, OperationLabelSource> | undefined;
    filters: PerfTableFilters;
}

function PerfComparisonRowInner({
    index,
    itemKey,
    measureRef,
    subRow,
    datasetIndex,
    isSelected,
    visibleColumns,
    operationLabels,
    filters,
    ...triggerProps
}: PerfComparisonRowProps) {
    return (
        <tr
            ref={measureRef}
            data-index={index}
            data-item-key={itemKey}
            aria-rowindex={index + FIRST_ITEM_ROW_INDEX}
            className={classNames(
                {
                    'missing-data': subRow !== undefined && isMissingPerfRow(subRow),
                    'signpost-op': subRow?.op_type === OpType.SIGNPOST,
                    'is-selected': isSelected,
                },
                'comparison-row',
                `pattern-${datasetIndex >= PATTERN_COUNT ? datasetIndex - PATTERN_COUNT : datasetIndex}`,
            )}
        >
            <PerfRowTriggersCell
                row={subRow}
                itemKey={itemKey}
                {...triggerProps}
            />
            {visibleColumns.map((column) => (
                <td
                    key={column.key}
                    className={classNames('cell', {
                        'align-right': column.key === ColumnKeys.MathFidelity,
                    })}
                >
                    {comparisonKeys.has(column.key) &&
                        subRow &&
                        formatCell(subRow, column, operationLabels, filters?.[column.key], true)}
                </td>
            ))}
        </tr>
    );
}

const PerfComparisonRow = memo(PerfComparisonRowInner);

interface PerfAdviceRowProps extends PerfVirtualRowProps {
    advice: string[];
    columnCount: number;
}

function PerfAdviceRowInner({ index, itemKey, measureRef, advice, columnCount }: PerfAdviceRowProps) {
    return (
        <tr
            ref={measureRef}
            data-index={index}
            data-item-key={itemKey}
            aria-rowindex={index + FIRST_ITEM_ROW_INDEX}
        >
            <td
                colSpan={columnCount}
                className='cell advice'
            >
                <ul>
                    {advice.map((line, adviceIndex) => (
                        <li key={`advice-${adviceIndex}`}>{line}</li>
                    ))}
                </ul>
            </td>
        </tr>
    );
}

const PerfAdviceRow = memo(PerfAdviceRowInner);

interface PerfSpacerRowProps {
    height: number;
    columnCount: number;
}

const PerfSpacerRow = ({ height, columnCount }: PerfSpacerRowProps) => (
    <tr
        className='perf-table-spacer'
        aria-hidden
    >
        <td
            colSpan={columnCount}
            style={{ height }}
        />
    </tr>
);

const getCacheHitSummary = (cacheHits: number, recorded: number, unrecorded: number): string => {
    // A 0% would read as every repeat missing, so say there is nothing to divide instead.
    if (recorded === 0) {
        return unrecorded > 0 ? `No cache results recorded\n(${unrecorded} unrecorded)` : 'No repeat calls';
    }

    const cacheHitPercent = (cacheHits / recorded) * 100;
    const baseSummary = `${formatPercentage(cacheHitPercent)} expected cache hits`;

    if (unrecorded > 0) {
        return `${baseSummary}\n(${unrecorded} unrecorded excluded)`;
    }

    return baseSummary;
};

const computeFooterTotals = (data: TypedPerfTableRow[], hideHostOps: boolean): Partial<Record<ColumnKeys, string>> => {
    const rows = data ?? [];
    let deviceTimeSum = 0;
    let opToOpGapSum = 0;
    let hostOpsCount = 0;
    let recordedRepeatOpsCount = 0;
    let unrecordedRepeatOpsCount = 0;
    let cacheHits = 0;

    for (const row of rows) {
        deviceTimeSum += row.device_time || 0;
        opToOpGapSum += row.op_to_op_gap || 0;

        if (isHostOp(row.bound)) {
            hostOpsCount++;
        }

        // The hit percentage is out of the repeats that recorded a result, as in `program_cache`
        // (`backend/ttnn_visualizer/agent/tools.py`). Unlike that tool, which reads the whole report,
        // this counts the rows the table shows: the selected range after any active filters. Whether
        // a row is a repeat is still decided over the loaded report, not the range. #2169 #2330
        const repeatCacheOutcome = getRepeatCacheOutcome(row);

        if (repeatCacheOutcome === RepeatCacheOutcome.UNRECORDED) {
            unrecordedRepeatOpsCount++;
        } else if (repeatCacheOutcome !== null) {
            recordedRepeatOpsCount++;

            if (repeatCacheOutcome === RepeatCacheOutcome.HIT) {
                cacheHits++;
            }
        }
    }

    const deviceOpsCount = rows.length - hostOpsCount;

    return {
        [ColumnKeys.TotalPercent]: '100%',
        [ColumnKeys.DeviceTime]: `${formatSize(deviceTimeSum, 2)} µs`,
        [ColumnKeys.OpCode]: hideHostOps
            ? `${deviceOpsCount} device ops`
            : `${rows.length} ops\n(${deviceOpsCount} device ops + ${hostOpsCount} host ops)`,
        [ColumnKeys.OpToOpGap]: `${formatSize(opToOpGapSum, 2)} µs`,
        [ColumnKeys.CacheHit]: getCacheHitSummary(cacheHits, recordedRepeatOpsCount, unrecordedRepeatOpsCount),
    };
};

export default PerformanceTable;
