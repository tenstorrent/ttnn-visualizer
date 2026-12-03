// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useCallback, useMemo } from 'react';
import { DurationBucket } from '../../definitions/PerfDurationHistogram';
import { ColumnKeys, PerfTableFilters } from '../../definitions/PerfTable';
import { TypedPerfTableRow } from '../../model/PerfTable';
import { OpType } from '../../definitions/Performance';
import {
    buildLogDecadeBuckets,
    getEmptyBucketMinUs,
    isDurationInSelectedBuckets,
} from '../../functions/durationBuckets';
import alignByOpCode from '../../functions/normalisePerformanceData';
import { Signpost } from '../../model/Signpost';
import sortAndFilterPerfTableData from '../../functions/sortAndFilterPerfTableData';
import { PERF_CHIP_FILTER_KEYS, PerfChipFilterKey, PerfChipFilterSelections } from '../../store/app';

interface UsePerfReportFilteringParams {
    data?: TypedPerfTableRow[];
    comparisonData?: TypedPerfTableRow[][];
    isNormalisationApplied: boolean;
    filters: PerfTableFilters;
    chipFilterSelections: PerfChipFilterSelections;
    activeDurationBucketFilterList: DurationBucket['minUs'][];
    filterBySignpost: (Signpost | null)[];
}

interface UsePerfReportFilteringReturn {
    processedRows: TypedPerfTableRow[];
    processedComparisonRows: TypedPerfTableRow[][];
    combinedRows: TypedPerfTableRow[];
    rawOpCodeOptions: TypedPerfTableRow[];
    durationBucketOptions: DurationBucket[];
    emptyDurationBucketMinUsSet: ReadonlySet<DurationBucket['minUs']>;
    filteredRows: TypedPerfTableRow[];
    filteredComparisonRowsList: TypedPerfTableRow[][];
}

const getRawOpCodeOptions = (rows: TypedPerfTableRow[]): TypedPerfTableRow[] => {
    const opCodes = new Set<TypedPerfTableRow['raw_op_code']>();

    // Keep first row for each raw op code and skip signposts.
    return rows.filter((row) => {
        if (row.op_type === OpType.SIGNPOST || opCodes.has(row.raw_op_code)) {
            return false;
        }

        opCodes.add(row.raw_op_code);
        return true;
    });
};

/** A chip filter backed by a set of selected values; an empty set means the filter is off. */
interface SetFilter {
    selected: ReadonlySet<unknown>;
    getValue: (row: TypedPerfTableRow) => unknown;
}

/** Keyed so a selected set can only be paired with the row field whose values it holds. */
const setFilter = <K extends keyof TypedPerfTableRow>(
    key: K,
    selected: ReadonlySet<TypedPerfTableRow[K]>,
): SetFilter => ({ selected, getValue: (row) => row[key] });

type ChipFilterSets = { [K in PerfChipFilterKey]: ReadonlySet<TypedPerfTableRow[K]> };

const getChipFilterSets = (selections: PerfChipFilterSelections): ChipFilterSets => ({
    raw_op_code: new Set(selections.raw_op_code),
    math_fidelity: new Set(selections.math_fidelity),
    buffer_type: new Set(selections.buffer_type),
    layout: new Set(selections.layout),
    op_category: new Set(selections.op_category),
});

// Generic over the key so each selected set stays paired with its own row field.
const getChipSetFilter = <K extends PerfChipFilterKey>(key: K, chipFilterSets: ChipFilterSets): SetFilter =>
    setFilter(key, chipFilterSets[key]);

// Compare with null explicitly rather than by truthiness: BufferType.DRAM is 0.
const isInFilterSet = (value: unknown, selected: ReadonlySet<unknown>) => value !== null && selected.has(value);

/**
 * Whether any dataset's row at `index` passes `isMatch`. Checked in place rather than collecting the
 * aligned rows: this runs once per row, on reports that can run to hundreds of thousands of rows.
 */
const hasMatchingAlignedRow = (
    datasets: TypedPerfTableRow[][],
    index: number,
    isMatch: (row: TypedPerfTableRow, datasetIndex: number) => boolean,
) =>
    datasets.some((dataset, datasetIndex) => {
        const row = dataset[index];

        return Boolean(row) && isMatch(row, datasetIndex);
    });

const usePerfReportFiltering = ({
    data,
    comparisonData,
    isNormalisationApplied,
    filters,
    chipFilterSelections,
    activeDurationBucketFilterList,
    filterBySignpost,
}: UsePerfReportFilteringParams): UsePerfReportFilteringReturn => {
    // Split inside the memo: destructuring the rest element in the render body would rebuild the
    // comparison array on every render even when the memo returns the same object, invalidating
    // combinedRows and every option set derived from it — two full passes over a report that can
    // run to hundreds of thousands of rows.
    const { processedRows, processedComparisonRows } = useMemo(() => {
        const rows = data || [];
        const compRows = comparisonData?.map((dataset) => dataset || []) || [];
        const [alignedRows, ...alignedComparisonRows] =
            isNormalisationApplied && rows.length > 0 && compRows.length > 0
                ? alignByOpCode(rows, compRows).data
                : [rows, ...compRows];

        return { processedRows: alignedRows, processedComparisonRows: alignedComparisonRows };
    }, [data, comparisonData, isNormalisationApplied]);

    const combinedRows = useMemo(
        () => [processedRows, ...processedComparisonRows].flat(),
        [processedRows, processedComparisonRows],
    );

    const rawOpCodeOptions = useMemo(() => getRawOpCodeOptions(combinedRows), [combinedRows]);
    // Built across every dataset so the option set — and therefore any selected tag — survives
    // switching comparison tabs, which swaps which report is primary.
    const durationBucketOptions = useMemo(() => buildLogDecadeBuckets(combinedRows), [combinedRows]);
    const emptyDurationBucketMinUsSet = useMemo(
        () => getEmptyBucketMinUs(combinedRows, durationBucketOptions),
        [combinedRows, durationBucketOptions],
    );
    const chipFilterSets = useMemo(() => getChipFilterSets(chipFilterSelections), [chipFilterSelections]);
    const durationBucketFilterSet = useMemo(
        () => new Set(activeDurationBucketFilterList),
        [activeDurationBucketFilterList],
    );
    const matchesDurationBucket = useCallback(
        (deviceTimeUs: TypedPerfTableRow['device_time']) =>
            isDurationInSelectedBuckets(deviceTimeUs, durationBucketOptions, durationBucketFilterSet),
        [durationBucketOptions, durationBucketFilterSet],
    );

    const { filteredRows, filteredComparisonRowsList } = useMemo(() => {
        // Every chip filter is resolved against the aligned rows, in both branches. Options come
        // from every dataset, so a value only a comparison row has must match there too, rather than
        // filtering the primary report alone and emptying both tables. One aligned row has to match
        // every active filter.
        const opCodeFilterValue = filters?.[ColumnKeys.OpCode]?.toLowerCase() || '';
        const hasOpCodeTextFilter = opCodeFilterValue.length > 0;
        const hasDurationFilter = durationBucketFilterSet.size > 0;
        // The single list of set-backed filters, one per chip filter in the store's registry: both the
        // active check and the matcher derive from it, so a filter cannot be matched without also
        // switching the filtering on.
        const setBackedFilters = PERF_CHIP_FILTER_KEYS.map((key) => getChipSetFilter(key, chipFilterSets));
        const activeSetFilters = setBackedFilters.filter(({ selected }) => selected.size > 0);
        const hasAlignedRowFilters = hasOpCodeTextFilter || hasDurationFilter || activeSetFilters.length > 0;
        // Set lookups run before the text check, which lower-cases the op code on every row it reaches.
        const matchesAlignedRowFilters = (row: TypedPerfTableRow) =>
            activeSetFilters.every(({ selected, getValue }) => isInFilterSet(getValue(row), selected)) &&
            (!hasDurationFilter || matchesDurationBucket(row.device_time)) &&
            (!hasOpCodeTextFilter || row.op_code.toLowerCase().includes(opCodeFilterValue));
        // The op code text filter is resolved on aligned rows above, so the per-dataset pass skips it.
        const filtersWithoutOpCode = {
            ...filters,
            [ColumnKeys.OpCode]: '',
        };
        // Only the op code filter is set from the UI today, so the per-dataset pass and the
        // membership checks against its output usually do nothing; skip them unless needed.
        const hasPerDatasetFilters = Object.values(filtersWithoutOpCode).some((value) => value.length > 0);

        if (!isNormalisationApplied) {
            const allDatasets = [processedRows, ...processedComparisonRows];
            const datasetsWithoutOpCodeFilter = hasPerDatasetFilters
                ? allDatasets.map((dataset) =>
                      sortAndFilterPerfTableData(dataset, {
                          filters: filtersWithoutOpCode,
                      }),
                  )
                : allDatasets;
            const datasetRowSets = hasPerDatasetFilters
                ? datasetsWithoutOpCodeFilter.map((dataset) => new Set(dataset))
                : null;
            const isInDataset = (row: TypedPerfTableRow, datasetIndex: number) =>
                !datasetRowSets || datasetRowSets[datasetIndex].has(row);

            if (!hasAlignedRowFilters) {
                const [filteredSourceRows, ...filteredComparisonRows] = datasetsWithoutOpCodeFilter.map((dataset) =>
                    sortAndFilterPerfTableData(dataset, { filterBySignpost }),
                );

                return {
                    filteredRows: filteredSourceRows || [],
                    filteredComparisonRowsList: filteredComparisonRows,
                };
            }

            const maxDatasetLength = allDatasets.reduce((length, dataset) => Math.max(length, dataset.length), 0);
            const keepRowMask = Array.from({ length: maxDatasetLength }, (_, index) =>
                hasMatchingAlignedRow(
                    allDatasets,
                    index,
                    (row, datasetIndex) => isInDataset(row, datasetIndex) && matchesAlignedRowFilters(row),
                ),
            );
            const [unifiedFilteredRows, ...unifiedFilteredComparisonRows] = allDatasets.map((dataset, datasetIndex) =>
                sortAndFilterPerfTableData(
                    dataset.filter((row, index) => isInDataset(row, datasetIndex) && keepRowMask[index]),
                    {
                        filterBySignpost,
                    },
                ),
            );

            return {
                filteredRows: unifiedFilteredRows || [],
                filteredComparisonRowsList: unifiedFilteredComparisonRows,
            };
        }

        const sourceRowSet = hasPerDatasetFilters
            ? new Set(sortAndFilterPerfTableData(processedRows, { filters: filtersWithoutOpCode }))
            : null;
        // Unlike the branch above, only the primary row is held to the per-dataset filters: aligned
        // rows share an index, so the primary row stands for it.
        const alignedDatasets = [processedRows, ...processedComparisonRows];
        const keepRowMask = processedRows.map((row, index) => {
            if (sourceRowSet && !sourceRowSet.has(row)) {
                return false;
            }

            if (!hasAlignedRowFilters) {
                return true;
            }

            return hasMatchingAlignedRow(alignedDatasets, index, matchesAlignedRowFilters);
        });

        const applyMask = (dataset: TypedPerfTableRow[]) => dataset.filter((_, index) => keepRowMask[index]);
        const filteredAlignedSourceRows = applyMask(processedRows);
        const filteredAlignedComparisonRows = processedComparisonRows.map(applyMask);

        return {
            filteredRows: sortAndFilterPerfTableData(filteredAlignedSourceRows, { filterBySignpost }),
            filteredComparisonRowsList: filteredAlignedComparisonRows.map((dataset) =>
                sortAndFilterPerfTableData(dataset, { filterBySignpost }),
            ),
        };
    }, [
        isNormalisationApplied,
        processedRows,
        filters,
        chipFilterSets,
        durationBucketFilterSet,
        matchesDurationBucket,
        filterBySignpost,
        processedComparisonRows,
    ]);

    return {
        processedRows,
        processedComparisonRows,
        combinedRows,
        rawOpCodeOptions,
        durationBucketOptions,
        emptyDurationBucketMinUsSet,
        filteredRows,
        filteredComparisonRowsList,
    };
};

export default usePerfReportFiltering;
