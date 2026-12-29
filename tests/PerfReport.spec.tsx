// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { Classes } from '@blueprintjs/core';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { useAtomValue } from 'jotai';
import { Mock, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import PerformanceReport from '../src/components/performance/PerfReport';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { PERF_DURATION_BUCKET_FILTER_PLACEHOLDER } from '../src/definitions/PerfDurationHistogram';
import { OpType } from '../src/definitions/Performance';
import {
    OperationCategories,
    StackedColumnKeys,
    StackedGroupBy,
    TypedStackedPerfRow,
} from '../src/definitions/StackedPerfTable';
import { MathFidelity } from '../src/definitions/MathFidelity';
import { DeviceOperationLayoutTypes } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';
import { TEST_IDS } from '../src/definitions/TestIds';
import { toOperationSummary } from './helpers/operationSummaries';
import { useGetNPEManifest, useOpToPerfIdFiltered, useOperationSummaries, usePerfMeta } from '../src/hooks/useAPI';
import {
    PERF_CHIP_FILTER_ATOMS,
    PERF_CHIP_FILTER_KEYS,
    PerfChipFilterKey,
    PerfChipFilterSelections,
    comparisonPerformanceReportListAtom,
    durationBucketFilterListAtom,
    isStackedViewAtom,
    perfChipFilterSelectionsAtom,
    stackedGroupByAtom,
} from '../src/store/app';
import { PERF_CHIP_FILTER_FIELDS } from '../src/definitions/PerfChipFilters';
import { formatDurationBucketRange } from '../src/functions/formatDurationBucketRange';
import { AtomProviderInitialValues } from './helpers/atomProvider';
import { TestProviders } from './helpers/TestProviders';
import openMultiSelect from './helpers/openMultiSelect';
import { openPopover } from './helpers/testForPortal';
import { DEFAULT_MAX_CORES } from '../src/functions/getCoreCount';
import { EventLogEvent, FilterSurface, PerfTableOption } from '../src/definitions/EventLogEvent';

const { recordEvent } = vi.hoisted(() => ({ recordEvent: vi.fn() }));

// jsdom lays nothing out, so render every row of the virtualised perf table.
vi.mock('@tanstack/react-virtual', () => import('./helpers/virtualizerRendersAllRows'));

vi.mock('../src/functions/recordEvent', () => ({ default: recordEvent }));

vi.mock('../src/hooks/useAPI.tsx', () => ({
    useGetNPEManifest: vi.fn(),
    useOpToPerfIdFiltered: vi.fn(),
    useOperationSummaries: vi.fn(),
    useOperationDetailQuery: vi.fn(() => ({ data: undefined })),
    usePerfMeta: vi.fn(),
}));

const COMPARISON_REPORT = 'report-b';
const SECOND_COMPARISON_REPORT = 'report-c';
/** Accessible name Blueprint gives a MultiSelect tag's dismiss button. */
const REMOVE_TAG_LABEL = 'Remove tag';
const WAIT_FOR_OPTIONS = { timeout: 1000 };

const row = (
    opCode: string,
    id = 1,
    deviceTime: number | null = null,
    opCategory: OperationCategories | null = null,
): TypedPerfTableRow =>
    ({
        op_type: OpType.DEVICE_OP,
        op_code: opCode,
        raw_op_code: opCode,
        advice: [],
        bound: null,
        isFirstHashOccurrence: true,
        device_time: deviceTime,
        op_category: opCategory,
        id,
    }) as unknown as TypedPerfTableRow;

const stackedRow = (opCode: string, deviceTimeUs: number, percent: number): TypedStackedPerfRow =>
    ({
        [StackedColumnKeys.Percent]: percent,
        [StackedColumnKeys.OpCode]: opCode,
        [StackedColumnKeys.Device]: 0,
        [StackedColumnKeys.DeviceTimeSumUs]: deviceTimeUs,
        [StackedColumnKeys.OpsCount]: 1,
    }) as unknown as TypedStackedPerfRow;

interface RenderOptions {
    isLoading?: boolean;
    isAwaitingRows?: boolean;
    isComparisonLoading?: boolean;
    comparisonPending?: boolean[];
    comparisonData?: TypedPerfTableRow[][];
    comparisonReports?: string[] | null;
    data?: TypedPerfTableRow[];
    stackedData?: TypedStackedPerfRow[];
    comparisonStackedData?: TypedStackedPerfRow[][];
    chipFilters?: Partial<PerfChipFilterSelections>;
    durationBucketFilterList?: number[];
    stackedGroupBy?: StackedGroupBy | null;
    hasLinkedOperations?: boolean;
    withSelectionsProbe?: boolean;
}

const CHIP_FILTER_SELECTIONS_TEST_ID = 'chip-filter-selections';
const DURATION_BUCKET_SELECTIONS_TEST_ID = 'duration-bucket-selections';

// The fields tag only values the rows offer, so a selection held while rows load shows only in the store.
function SelectionsProbe() {
    const chipSelections = useAtomValue(perfChipFilterSelectionsAtom);
    const durationBuckets = useAtomValue(durationBucketFilterListAtom);

    return (
        <>
            <span data-testid={CHIP_FILTER_SELECTIONS_TEST_ID}>{JSON.stringify(chipSelections)}</span>
            <span data-testid={DURATION_BUCKET_SELECTIONS_TEST_ID}>{JSON.stringify(durationBuckets)}</span>
        </>
    );
}

const readSelections = (): PerfChipFilterSelections =>
    JSON.parse(screen.getByTestId(CHIP_FILTER_SELECTIONS_TEST_ID).textContent ?? '{}');

const readDurationBuckets = (): number[] =>
    JSON.parse(screen.getByTestId(DURATION_BUCKET_SELECTIONS_TEST_ID).textContent ?? '[]');

function reportUnderTest({
    isLoading = false,
    isAwaitingRows = false,
    isComparisonLoading = false,
    comparisonPending = [],
    comparisonData = [],
    comparisonReports = null,
    data = [row('Matmul')],
    stackedData = [],
    comparisonStackedData = [],
    chipFilters = {},
    durationBucketFilterList = [],
    stackedGroupBy = null,
    // The route derives this from the whole report's links; the rows passed stand in for it.
    hasLinkedOperations = data.some((dataRow) => dataRow.op !== undefined),
    withSelectionsProbe = false,
}: RenderOptions = {}) {
    const initialAtomValues: AtomProviderInitialValues = [];

    if (stackedGroupBy) {
        initialAtomValues.push([isStackedViewAtom, true], [stackedGroupByAtom, stackedGroupBy]);
    }

    if (comparisonReports) {
        initialAtomValues.push([comparisonPerformanceReportListAtom, comparisonReports]);
    }

    PERF_CHIP_FILTER_KEYS.forEach((key) => {
        const selected = chipFilters[key];

        if (selected && selected.length > 0) {
            initialAtomValues.push([PERF_CHIP_FILTER_ATOMS[key], selected]);
        }
    });

    if (durationBucketFilterList.length > 0) {
        initialAtomValues.push([durationBucketFilterListAtom, durationBucketFilterList]);
    }

    return (
        <TestProviders initialAtomValues={initialAtomValues}>
            <PerformanceReport
                data={data}
                comparisonData={comparisonData}
                stackedData={stackedData}
                comparisonStackedData={comparisonStackedData}
                isLoading={isLoading}
                isAwaitingRows={isAwaitingRows}
                isComparisonLoading={isComparisonLoading}
                comparisonPending={comparisonPending}
                maxCores={DEFAULT_MAX_CORES}
                hasLinkedOperations={hasLinkedOperations}
            />
            {withSelectionsProbe && <SelectionsProbe />}
        </TestProviders>
    );
}

function renderReport(options: RenderOptions = {}) {
    let currentOptions = options;
    const view = render(reportUnderTest(currentOptions));

    return {
        ...view,
        // A step names only what changed. The store hydrates once, so a step never undoes the report's own pruning.
        rerenderWith: (changes: RenderOptions) => {
            currentOptions = { ...currentOptions, ...changes };
            view.rerender(reportUnderTest(currentOptions));
        },
    };
}

afterEach(cleanup);

// Text highlighting splits a matching cell, so read whole rows rather than querying by text. The
// match is a substring: 'Reshape' also finds a 'ReshapeView' row.
const getRowsContaining = (text: string) =>
    Array.from(screen.getByRole('table').querySelectorAll('tbody tr')).filter((tableRow) =>
        tableRow.textContent?.includes(text),
    );

// The primary row and its comparison sub-row both survive: the filter must not empty either table.
function expectRowInBothReports(text: string) {
    const tableRows = getRowsContaining(text);

    expect(tableRows.some((tableRow) => tableRow.classList.contains('comparison-row'))).toBe(true);
    expect(tableRows.some((tableRow) => !tableRow.classList.contains('comparison-row'))).toBe(true);
}

// Normalisation is on by default; switching it off needs a comparison report to enable the toggle.
function setNormalisation(isOn: boolean) {
    if (!isOn) {
        fireEvent.click(screen.getByLabelText('Normalise data'));
    }

    expect(screen.getByLabelText('Normalise data')).toHaveProperty('checked', isOn);
}

beforeEach(() => {
    recordEvent.mockClear();
    (useGetNPEManifest as Mock).mockReturnValue({ data: [], error: null });
    (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
    (useOperationSummaries as Mock).mockReturnValue({ data: [] });
    (usePerfMeta as Mock).mockReturnValue({ data: null, isLoading: false });
});

describe('PerformanceReport loading state', () => {
    it('skeletons the active tab while a comparison dataset loads, even though active rows are present', () => {
        renderReport({ isComparisonLoading: true });

        expect(screen.getByTestId(TEST_IDS.PERF_TABLE_SKELETON)).toBeInTheDocument();
        // The already-loaded active rows are hidden behind the skeleton rather than popping in alongside
        // the incoming comparison sub-rows.
        expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
    });

    it('renders active rows without a skeleton once both datasets are loaded', () => {
        renderReport();

        expect(screen.queryByTestId(TEST_IDS.PERF_TABLE_SKELETON)).toBeNull();
        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
    });

    it('skeletons a comparison tab while its dataset loads instead of flashing the empty state', () => {
        renderReport({
            isComparisonLoading: true,
            comparisonData: [[row('Matmul')]],
            comparisonReports: [COMPARISON_REPORT],
        });

        fireEvent.click(screen.getByRole('tab', { name: COMPARISON_REPORT }));

        expect(screen.getByTestId(TEST_IDS.PERF_TABLE_SKELETON)).toBeInTheDocument();
        expect(screen.queryByText('No data to display')).not.toBeInTheDocument();
    });

    // Added beside a loaded comparison, so the set is not loading, but this one has no rows yet (#2458).
    it('skeletons a comparison tab still being read while the others show their rows', () => {
        renderReport({
            comparisonPending: [false, true],
            comparisonData: [[row('Matmul')], []],
            comparisonReports: [COMPARISON_REPORT, 'added-report'],
        });

        expect(screen.queryByTestId(TEST_IDS.PERF_TABLE_SKELETON)).toBeNull();

        fireEvent.click(screen.getByRole('tab', { name: 'added-report' }));

        expect(screen.getByTestId(TEST_IDS.PERF_TABLE_SKELETON)).toBeInTheDocument();
        expect(screen.queryByText('No data to display')).not.toBeInTheDocument();
    });

    it('leaves a comparison tab still being read enabled rather than calling it unmatched', () => {
        renderReport({
            comparisonPending: [false, true],
            comparisonData: [[row('Matmul')], []],
            comparisonReports: [COMPARISON_REPORT, 'added-report'],
        });

        expect(screen.getByRole('tab', { name: 'added-report' })).not.toHaveAttribute('aria-disabled', 'true');
    });
});

describe('PerformanceReport raw op code filter', () => {
    it('shows only rows matching the hydrated raw op code filter atom', () => {
        renderReport({
            data: [row('Matmul', 1), row('Conv2d', 2)],
            chipFilters: { raw_op_code: ['Matmul'] },
        });

        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(screen.queryByText('Conv2d')).not.toBeInTheDocument();
    });
});

describe('PerformanceReport op category filter', () => {
    it('shows only rows in a selected op category', () => {
        renderReport({
            data: [row('AllGather', 1, 5, OperationCategories.CCL), row('Matmul', 2, 5, OperationCategories.COMPUTE)],
            chipFilters: { op_category: [OperationCategories.CCL] },
        });

        expect(screen.getAllByText('AllGather').length).toBeGreaterThan(0);
        expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
    });

    it('prunes a selected category that the data does not contain instead of emptying the table', () => {
        renderReport({
            data: [row('Matmul', 1, 5, OperationCategories.COMPUTE)],
            chipFilters: { op_category: [OperationCategories.CCL] },
        });

        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
    });

    it('shares out only the filtered rows in the category breakdown', () => {
        renderReport({
            data: [row('AllGather', 1, 30, OperationCategories.CCL), row('Matmul', 2, 70, OperationCategories.COMPUTE)],
            chipFilters: { op_category: [OperationCategories.CCL] },
        });

        const breakdown = screen.getByTestId(TEST_IDS.PERF_OP_CATEGORY_BREAKDOWN);

        expect(breakdown).toHaveTextContent('CCL 100%');
        expect(breakdown).toHaveTextContent('Compute 0%');
    });

    it('keeps a comparison-only match with normalisation on', () => {
        renderReport({
            data: [row('Matmul', 1, 5, OperationCategories.COMPUTE), row('Reshape', 2, 5, OperationCategories.TM)],
            comparisonData: [
                [row('Matmul', 1, 5, OperationCategories.COMPUTE), row('Reshape', 2, 5, OperationCategories.OTHER)],
            ],
            comparisonReports: [COMPARISON_REPORT],
            chipFilters: { op_category: [OperationCategories.OTHER] },
        });

        expect(screen.getByLabelText('Normalise data')).toBeChecked();
        expectRowInBothReports('Reshape');
        expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
    });

    it('keeps a comparison-only match with normalisation turned off', () => {
        renderReport({
            data: [row('Matmul', 1, 5, OperationCategories.COMPUTE), row('Reshape', 2, 5, OperationCategories.TM)],
            comparisonData: [
                [row('Matmul', 1, 5, OperationCategories.COMPUTE), row('Reshape', 2, 5, OperationCategories.OTHER)],
            ],
            comparisonReports: [COMPARISON_REPORT],
            chipFilters: { op_category: [OperationCategories.OTHER] },
        });

        fireEvent.click(screen.getByLabelText('Normalise data'));

        expectRowInBothReports('Reshape');
        expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
    });
});

describe('PerformanceReport chip filter registry', () => {
    // A value of each filter's field that the rows below never hold. Mapped over every key, so a new
    // chip filter fails to compile here until it has a pruning case.
    const STALE_VALUE_BY_KEY: { [K in PerfChipFilterKey]: TypedPerfTableRow[K] } = {
        raw_op_code: 'Softmax',
        math_fidelity: MathFidelity.HiFi4,
        buffer_type: BufferType.L1,
        layout: DeviceOperationLayoutTypes.TILE,
        op_category: OperationCategories.CCL,
    };

    // A value of each filter's field that the settled rows below hold.
    const HELD_VALUE_BY_KEY: { [K in PerfChipFilterKey]: TypedPerfTableRow[K] } = {
        raw_op_code: 'Matmul',
        math_fidelity: MathFidelity.LoFi,
        buffer_type: BufferType.DRAM,
        layout: DeviceOperationLayoutTypes.ROW_MAJOR,
        op_category: OperationCategories.COMPUTE,
    };

    const renderWithSelection = (key: PerfChipFilterKey, rows: TypedPerfTableRow[]) =>
        renderReport({ data: rows, chipFilters: { [key]: [STALE_VALUE_BY_KEY[key]] }, withSelectionsProbe: true });

    // The settled row's 5 µs falls in the 1 µs bucket; nothing reaches the 1000 µs one.
    const HELD_BUCKET = 1;
    const STALE_BUCKET = 1000;

    // Rows still being read arrive as an empty list, which offers no value to keep (#2498).
    it.each(PERF_CHIP_FILTER_KEYS)(
        'holds a %s selection until the rows are read, then prunes what they lack',
        (key) => {
            const selected = [HELD_VALUE_BY_KEY[key], STALE_VALUE_BY_KEY[key]];
            const { rerenderWith } = renderReport({
                data: [],
                isAwaitingRows: true,
                chipFilters: { [key]: selected },
                durationBucketFilterList: [HELD_BUCKET, STALE_BUCKET],
                withSelectionsProbe: true,
            });

            expect(readSelections()[key]).toEqual(selected);
            expect(readDurationBuckets()).toEqual([HELD_BUCKET, STALE_BUCKET]);

            rerenderWith({ data: [{ ...row('Matmul', 1, 5), [key]: HELD_VALUE_BY_KEY[key] }], isAwaitingRows: false });

            expect(readSelections()[key]).toEqual([HELD_VALUE_BY_KEY[key]]);
            expect(readDurationBuckets()).toEqual([HELD_BUCKET]);
        },
    );

    it.each(PERF_CHIP_FILTER_KEYS)('prunes a %s selection the rows do not hold', (key) => {
        renderWithSelection(key, [row('Matmul', 1, 5)]);

        expect(readSelections()[key]).toEqual([]);
        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
    });

    it.each(PERF_CHIP_FILTER_KEYS)('keeps a %s selection the rows hold', (key) => {
        renderWithSelection(key, [{ ...row('Matmul', 1, 5), [key]: STALE_VALUE_BY_KEY[key] }]);

        expect(readSelections()[key]).toEqual([STALE_VALUE_BY_KEY[key]]);
    });

    // From the store's registry rather than the UI's own list, so a key missing from the UI fails here.
    const STANDARD_VIEW_KEYS = PERF_CHIP_FILTER_KEYS.filter((key) => key !== 'raw_op_code');

    it('renders a field for each Standard view filter, and none of them in the Stacked view', () => {
        renderReport();

        STANDARD_VIEW_KEYS.forEach((key) => {
            expect(screen.getByPlaceholderText(PERF_CHIP_FILTER_FIELDS[key].placeholder)).toBeInTheDocument();
        });

        cleanup();
        renderReport({ stackedGroupBy: StackedGroupBy.OP });

        STANDARD_VIEW_KEYS.forEach((key) => {
            expect(screen.queryByPlaceholderText(PERF_CHIP_FILTER_FIELDS[key].placeholder)).not.toBeInTheDocument();
        });
        expect(screen.getByPlaceholderText(PERF_CHIP_FILTER_FIELDS.raw_op_code.placeholder)).toBeInTheDocument();
    });
});

describe('PerformanceReport filters across a report reload', () => {
    // The reload drops the Reshape rows, the only ones in CCL or the 1000 µs bucket. Other and the 100 µs bucket
    // sit only on the delayed comparison's Matmul, so pruning before that report is read would drop them too.
    const BEFORE_RELOAD = {
        active: [row('Matmul', 1, 5, OperationCategories.COMPUTE), row('Reshape', 2, 5000, OperationCategories.CCL)],
        delayed: [row('Matmul', 1, 500, OperationCategories.OTHER), row('Reshape', 2, 5000, OperationCategories.CCL)],
    };
    const AFTER_RELOAD = {
        active: [row('Matmul', 1, 5, OperationCategories.COMPUTE)],
        delayed: [row('Matmul', 1, 500, OperationCategories.OTHER)],
    };
    const SELECTED_CATEGORIES = [OperationCategories.COMPUTE, OperationCategories.OTHER, OperationCategories.CCL];
    const SELECTED_BUCKETS = [1, 100, 1000];

    const renderWithFilters = (options: RenderOptions) =>
        renderReport({
            chipFilters: { op_category: SELECTED_CATEGORIES },
            durationBucketFilterList: SELECTED_BUCKETS,
            withSelectionsProbe: true,
            ...options,
        });

    const expectSelections = (categories: OperationCategories[], buckets: number[]) => {
        expect(readSelections().op_category).toEqual(categories);
        expect(readDurationBuckets()).toEqual(buckets);
    };

    const expectEverySelectionHeld = () => expectSelections(SELECTED_CATEGORIES, SELECTED_BUCKETS);

    const expectOnlyDroppedValuesPruned = () =>
        expectSelections([OperationCategories.COMPUTE, OperationCategories.OTHER], [1, 100]);

    // No pending flags are passed, so once the active report is in only the set's loading flag holds the filters.
    it('holds the filters while the comparison lags the active report, then prunes what neither holds', () => {
        const { rerenderWith } = renderWithFilters({
            data: BEFORE_RELOAD.active,
            comparisonData: [BEFORE_RELOAD.delayed],
            comparisonReports: [COMPARISON_REPORT],
        });

        expectEverySelectionHeld();

        rerenderWith({ data: [], isAwaitingRows: true, comparisonData: [[]], isComparisonLoading: true });

        expectEverySelectionHeld();

        rerenderWith({ data: AFTER_RELOAD.active, isAwaitingRows: false });

        expectEverySelectionHeld();

        rerenderWith({ comparisonData: [AFTER_RELOAD.delayed], isComparisonLoading: false });

        expectOnlyDroppedValuesPruned();
    });

    // With one comparison in, the set no longer counts as loading: only the other's pending flag holds the filters.
    it('holds the filters while one of two comparisons is still being read, then prunes what none holds', () => {
        const { rerenderWith } = renderWithFilters({
            data: BEFORE_RELOAD.active,
            comparisonData: [BEFORE_RELOAD.active, BEFORE_RELOAD.delayed],
            comparisonReports: [COMPARISON_REPORT, SECOND_COMPARISON_REPORT],
        });

        expectEverySelectionHeld();

        rerenderWith({
            data: [],
            isAwaitingRows: true,
            comparisonData: [[], []],
            isComparisonLoading: true,
            comparisonPending: [true, true],
        });

        expectEverySelectionHeld();

        rerenderWith({
            data: AFTER_RELOAD.active,
            isAwaitingRows: false,
            comparisonData: [AFTER_RELOAD.active, []],
            isComparisonLoading: false,
            comparisonPending: [false, true],
        });

        expectEverySelectionHeld();

        rerenderWith({
            comparisonData: [AFTER_RELOAD.active, AFTER_RELOAD.delayed],
            comparisonPending: [false, false],
        });

        expectOnlyDroppedValuesPruned();
    });

    // A failed comparison read settles with no rows, so unlike a failed active read it lifts the hold.
    it('prunes what only the comparison held when its read fails', () => {
        const { rerenderWith } = renderWithFilters({
            data: BEFORE_RELOAD.active,
            comparisonData: [BEFORE_RELOAD.delayed],
            comparisonReports: [COMPARISON_REPORT],
        });

        expectEverySelectionHeld();

        rerenderWith({
            data: [],
            isAwaitingRows: true,
            comparisonData: [[]],
            isComparisonLoading: true,
            comparisonPending: [true],
        });

        expectEverySelectionHeld();

        rerenderWith({
            data: AFTER_RELOAD.active,
            isAwaitingRows: false,
            isComparisonLoading: false,
            comparisonPending: [false],
        });

        expectSelections([OperationCategories.COMPUTE], [1]);
    });

    // The route sets isAwaitingRows with isLoading, but the report holds the filters on isLoading alone too.
    it('holds the filters while only isLoading is set, then prunes what the rows lack', () => {
        const { rerenderWith } = renderWithFilters({ data: [], isLoading: true });

        expectEverySelectionHeld();

        rerenderWith({ data: AFTER_RELOAD.active, isLoading: false });

        expectSelections([OperationCategories.COMPUTE], [1]);
    });
});

describe('PerformanceReport filters resolved on aligned rows', () => {
    // Four rows per report so a normalised comparison stays within alignByOpCode's missing limit.
    const withOpCode = (base: TypedPerfTableRow, opCode: string) => ({ ...base, op_code: opCode });

    it.each([true, false])(
        'keeps a row whose op code text only the comparison report matches (normalised: %s)',
        (isNormalised) => {
            renderReport({
                data: [
                    row('Softmax', 1, 5),
                    withOpCode(row('Matmul', 2, 5), 'Matmul 64x64'),
                    row('Reshape', 3, 5),
                    row('Tilize', 4, 5),
                ],
                comparisonData: [
                    [
                        row('Softmax', 11, 5),
                        withOpCode(row('Matmul', 12, 5), 'Matmul 128x128'),
                        row('Reshape', 13, 5),
                        row('Tilize', 14, 5),
                    ],
                ],
                comparisonReports: [COMPARISON_REPORT],
            });

            setNormalisation(isNormalised);
            fireEvent.change(screen.getByPlaceholderText('Filter by operation name'), {
                target: { value: '128x128' },
            });

            expectRowInBothReports('Matmul');
            expect(getRowsContaining('Softmax')).toHaveLength(0);
            expect(getRowsContaining('Reshape')).toHaveLength(0);
            expect(getRowsContaining('Tilize')).toHaveLength(0);
        },
    );

    it.each([true, false])(
        'needs one aligned row to match every active filter, not each filter on some row (normalised: %s)',
        (isNormalised) => {
            renderReport({
                data: [
                    row('Softmax', 1, 5, OperationCategories.COMPUTE),
                    row('Matmul', 2, 5, OperationCategories.COMPUTE),
                    row('Reshape', 3, 5, OperationCategories.TM),
                    row('Tilize', 4, 5, OperationCategories.DM),
                ],
                comparisonData: [
                    [
                        row('Softmax', 11, 5, OperationCategories.COMPUTE),
                        row('Matmul', 12, 5, OperationCategories.COMPUTE),
                        // Other, but slow: no single Reshape row is both Other and in the 1-10 µs bucket.
                        row('Reshape', 13, 500, OperationCategories.OTHER),
                        // Other and fast, so the table still renders a matching row.
                        row('Tilize', 14, 5, OperationCategories.OTHER),
                    ],
                ],
                comparisonReports: [COMPARISON_REPORT],
                chipFilters: { op_category: [OperationCategories.OTHER] },
                durationBucketFilterList: [1],
            });

            setNormalisation(isNormalised);

            expectRowInBothReports('Tilize');
            expect(getRowsContaining('Reshape')).toHaveLength(0);
        },
    );

    it.each([true, false])(
        'needs one aligned row to match a set filter and another filter together (normalised: %s)',
        (isNormalised) => {
            const withLayout = (base: TypedPerfTableRow, layout: DeviceOperationLayoutTypes) => ({ ...base, layout });

            renderReport({
                data: [
                    withLayout(row('Softmax', 1, 5, OperationCategories.COMPUTE), DeviceOperationLayoutTypes.TILE),
                    withLayout(row('Matmul', 2, 5, OperationCategories.COMPUTE), DeviceOperationLayoutTypes.TILE),
                    // Row major, but Compute: only the comparison Reshape is Other.
                    withLayout(row('Reshape', 3, 5, OperationCategories.COMPUTE), DeviceOperationLayoutTypes.ROW_MAJOR),
                    withLayout(row('Tilize', 4, 5, OperationCategories.DM), DeviceOperationLayoutTypes.ROW_MAJOR),
                ],
                comparisonData: [
                    [
                        withLayout(row('Softmax', 11, 5, OperationCategories.COMPUTE), DeviceOperationLayoutTypes.TILE),
                        withLayout(row('Matmul', 12, 5, OperationCategories.COMPUTE), DeviceOperationLayoutTypes.TILE),
                        withLayout(row('Reshape', 13, 5, OperationCategories.OTHER), DeviceOperationLayoutTypes.TILE),
                        // Row major and Other, so the table still renders a matching row. The primary
                        // Tilize is row major too, so only the Reshape assertion depends on one row
                        // matching both filters.
                        withLayout(
                            row('Tilize', 14, 5, OperationCategories.OTHER),
                            DeviceOperationLayoutTypes.ROW_MAJOR,
                        ),
                    ],
                ],
                comparisonReports: [COMPARISON_REPORT],
                chipFilters: {
                    op_category: [OperationCategories.OTHER],
                    layout: [DeviceOperationLayoutTypes.ROW_MAJOR],
                },
            });

            setNormalisation(isNormalised);

            expectRowInBothReports('Tilize');
            expect(getRowsContaining('Reshape')).toHaveLength(0);
        },
    );

    // Normalisation aligns rows by raw op code, so only the unnormalised view can pair rows whose
    // raw op codes differ.
    it('keeps a row whose raw op code only the comparison report has, with normalisation off', async () => {
        renderReport({
            data: [row('Softmax', 1, 5), row('Matmul', 2, 5), row('Reshape', 3, 5), row('Tilize', 4, 5)],
            comparisonData: [
                [row('Softmax', 11, 5), row('Matmul', 12, 5), row('ReshapeView', 13, 5), row('Tilize', 14, 5)],
            ],
            comparisonReports: [COMPARISON_REPORT],
        });

        // Normalised, the unmatched ReshapeView row becomes a placeholder and is not offered, so
        // switch off first and pick it from the select.
        setNormalisation(false);
        await openMultiSelect('Select Op Codes...');
        // Wait for the option itself: the popover's portal can mount before its items do.
        fireEvent.click(await screen.findByRole('checkbox', { name: 'ReshapeView' }, WAIT_FOR_OPTIONS));

        // The substring match finds the comparison's ReshapeView row as well.
        expectRowInBothReports('Reshape');
        expect(getRowsContaining('Matmul')).toHaveLength(0);
    });
});

describe('PerformanceReport set filters resolved on aligned rows', () => {
    // 'match' is the filtered value, 'other' a value the filter excludes, and 'none' how a row with
    // no value arrives. DRAM is the filtered value because BufferType.DRAM is 0: a truthiness check
    // in the matcher would drop it.
    type Variant = 'match' | 'other' | 'none';

    const cases = [
        {
            name: 'math fidelity',
            withValue: (base: TypedPerfTableRow, variant: Variant) => ({
                ...base,
                // The parser leaves math fidelity as an empty string rather than null.
                math_fidelity: { match: MathFidelity.LoFi, other: MathFidelity.HiFi4, none: '' }[variant],
            }),
            filters: { chipFilters: { math_fidelity: [MathFidelity.LoFi] } },
        },
        {
            name: 'buffer type',
            withValue: (base: TypedPerfTableRow, variant: Variant) => ({
                ...base,
                buffer_type: { match: BufferType.DRAM, other: BufferType.L1, none: null }[variant],
            }),
            filters: { chipFilters: { buffer_type: [BufferType.DRAM] } },
        },
        {
            name: 'layout',
            withValue: (base: TypedPerfTableRow, variant: Variant) => ({
                ...base,
                layout: {
                    match: DeviceOperationLayoutTypes.ROW_MAJOR,
                    other: DeviceOperationLayoutTypes.TILE,
                    none: null,
                }[variant],
            }),
            filters: { chipFilters: { layout: [DeviceOperationLayoutTypes.ROW_MAJOR] } },
        },
    ];

    describe.each(cases)('$name', ({ withValue, filters }) => {
        // Only the comparison's Reshape holds the filtered value, so filtering the primary report
        // by itself would empty both tables.
        it.each([true, false])('keeps a comparison-only match (normalised: %s)', (isNormalised) => {
            renderReport({
                data: [withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'other')],
                comparisonData: [[withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'match')]],
                comparisonReports: [COMPARISON_REPORT],
                ...filters,
            });

            setNormalisation(isNormalised);

            expectRowInBothReports('Reshape');
            expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
        });

        it.each([true, false])(
            'keeps a primary row with no value when its comparison row matches (normalised: %s)',
            (isNormalised) => {
                renderReport({
                    data: [withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'none')],
                    comparisonData: [
                        [withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'match')],
                    ],
                    comparisonReports: [COMPARISON_REPORT],
                    ...filters,
                });

                setNormalisation(isNormalised);

                expectRowInBothReports('Reshape');
                expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
            },
        );

        // Only the primary report's Reshape holds the filtered value. The comparison-only cases
        // above never exercise a match on the primary row itself.
        it.each([true, false])('keeps a primary-only match (normalised: %s)', (isNormalised) => {
            renderReport({
                data: [withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'match')],
                comparisonData: [[withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'other')]],
                comparisonReports: [COMPARISON_REPORT],
                ...filters,
            });

            setNormalisation(isNormalised);

            expectRowInBothReports('Reshape');
            expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
        });

        // With no comparison report, normalisation switches off, so this filters one dataset in the
        // unnormalised branch.
        it('filters a single report', () => {
            renderReport({
                data: [
                    withValue(row('Matmul', 1, 5), 'other'),
                    withValue(row('Reshape', 2, 5), 'match'),
                    withValue(row('Softmax', 3, 5), 'none'),
                ],
                ...filters,
            });

            expect(getRowsContaining('Reshape').length).toBeGreaterThan(0);
            expect(getRowsContaining('Matmul')).toHaveLength(0);
            // A row with no value never matches an active filter.
            expect(getRowsContaining('Softmax')).toHaveLength(0);
        });

        // Both comparison loops cover every report, not just the first.
        it.each([true, false])(
            'keeps a match only the second comparison report has (normalised: %s)',
            (isNormalised) => {
                renderReport({
                    data: [withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'other')],
                    comparisonData: [
                        [withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'other')],
                        [withValue(row('Matmul', 1, 5), 'other'), withValue(row('Reshape', 2, 5), 'match')],
                    ],
                    comparisonReports: [COMPARISON_REPORT, SECOND_COMPARISON_REPORT],
                    ...filters,
                });

                setNormalisation(isNormalised);

                expectRowInBothReports('Reshape');
                expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
            },
        );
    });
});

describe('PerformanceReport set filter with several values selected', () => {
    it('keeps rows matching any selected value', () => {
        renderReport({
            data: [
                { ...row('Matmul', 1, 5), layout: DeviceOperationLayoutTypes.TILE },
                { ...row('Reshape', 2, 5), layout: DeviceOperationLayoutTypes.ROW_MAJOR },
                { ...row('Softmax', 3, 5), layout: null },
            ],
            chipFilters: { layout: [DeviceOperationLayoutTypes.TILE, DeviceOperationLayoutTypes.ROW_MAJOR] },
        });

        expect(getRowsContaining('Matmul').length).toBeGreaterThan(0);
        expect(getRowsContaining('Reshape').length).toBeGreaterThan(0);
        expect(getRowsContaining('Softmax')).toHaveLength(0);
    });
});

describe('PerformanceReport sorting with a normalised comparison', () => {
    // Four rows so one missing op stays under alignByOpCode's 30% missing limit.
    const OP_CODES = ['MISSING - AllGather', 'AllGather', 'Matmul', 'Reshape', 'Softmax'];
    const getTableRowLabels = () =>
        Array.from(screen.getByRole('table').querySelectorAll('tbody tr')).map((tableRow) => {
            const opCode = OP_CODES.find((code) => tableRow.textContent?.includes(code)) ?? '';

            return tableRow.classList.contains('comparison-row') ? `sub:${opCode}` : opCode;
        });

    it('keeps the missing-op placeholder under its primary row when sorting by category', () => {
        renderReport({
            data: [
                row('Matmul', 1, 5, OperationCategories.COMPUTE),
                row('AllGather', 2, 5, OperationCategories.CCL),
                row('Reshape', 3, 5, OperationCategories.TM),
                row('Softmax', 4, 5, OperationCategories.COMPUTE),
            ],
            comparisonData: [
                [
                    row('Matmul', 11, 5, OperationCategories.COMPUTE),
                    row('Reshape', 13, 5, OperationCategories.TM),
                    row('Softmax', 14, 5, OperationCategories.COMPUTE),
                ],
            ],
            comparisonReports: [COMPARISON_REPORT],
        });

        expect(screen.getByLabelText('Normalise data')).toBeChecked();

        fireEvent.click(screen.getByRole('button', { name: /^Category/ }));

        expect(getTableRowLabels()).toEqual([
            'AllGather',
            'sub:MISSING - AllGather',
            'Matmul',
            'sub:Matmul',
            'Softmax',
            'sub:Softmax',
            'Reshape',
            'sub:Reshape',
        ]);
    });
});

describe('PerformanceReport duration bucket filter', () => {
    it('shows only rows whose device time bins into a selected bucket', () => {
        renderReport({
            data: [row('Matmul', 1, 5), row('Conv2d', 2, 500)],
            durationBucketFilterList: [1],
        });

        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(screen.queryByText('Conv2d')).not.toBeInTheDocument();
    });

    it('unions several selected buckets', () => {
        renderReport({
            data: [row('Matmul', 1, 5), row('Conv2d', 2, 50), row('Reduce', 3, 500)],
            durationBucketFilterList: [1, 100],
        });

        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(screen.getAllByText('Reduce').length).toBeGreaterThan(0);
        expect(screen.queryByText('Conv2d')).not.toBeInTheDocument();
    });

    it('drops rows with no device time while a bucket is selected', () => {
        renderReport({
            data: [row('Matmul', 1, 5), row('Conv2d', 2, null)],
            durationBucketFilterList: [1],
        });

        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(screen.queryByText('Conv2d')).not.toBeInTheDocument();
    });

    it('prunes a selected bucket that the data does not contain instead of emptying the table', () => {
        renderReport({
            data: [row('Matmul', 1, 5), row('Conv2d', 2, 8)],
            // 1000us has no rows, so no bucket spans it and the stale selection must be discarded
            durationBucketFilterList: [1000],
        });

        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(screen.getAllByText('Conv2d').length).toBeGreaterThan(0);
    });

    it('keeps an index whose comparison row alone falls in the bucket', () => {
        renderReport({
            data: [row('Matmul', 1, 5), row('Conv2d', 2, 5)],
            comparisonData: [[row('Matmul', 1, 5), row('Conv2d', 2, 500)]],
            comparisonReports: [COMPARISON_REPORT],
            durationBucketFilterList: [100],
        });

        // Only the comparison report is slow here, which is the case worth surfacing
        expect(screen.getAllByText('Conv2d').length).toBeGreaterThan(0);
        expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
    });

    it('keeps a comparison-only match with normalisation turned off', () => {
        renderReport({
            data: [row('Matmul', 1, 5), row('Conv2d', 2, 5)],
            comparisonData: [[row('Matmul', 1, 5), row('Conv2d', 2, 500)]],
            comparisonReports: [COMPARISON_REPORT],
            durationBucketFilterList: [100],
        });

        fireEvent.click(screen.getByLabelText('Normalise data'));

        expect(screen.getAllByText('Conv2d').length).toBeGreaterThan(0);
        expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
    });

    it('keeps a comparison-only bucket selected when that comparison tab is opened', () => {
        renderReport({
            // No active-report row reaches 100us, so options built per dataset would prune the selection
            data: [row('Matmul', 1, 5), row('Conv2d', 2, 5)],
            comparisonData: [[row('Matmul', 1, 5), row('Conv2d', 2, 500)]],
            comparisonReports: [COMPARISON_REPORT],
            durationBucketFilterList: [100],
        });

        fireEvent.click(screen.getByRole('tab', { name: COMPARISON_REPORT }));

        expect(screen.getAllByText(formatDurationBucketRange(100, 1000)).length).toBeGreaterThan(0);
        expect(screen.getAllByText('Conv2d').length).toBeGreaterThan(0);
        expect(screen.queryByText('Matmul')).not.toBeInTheDocument();
    });
});

describe('PerformanceReport duration bucket options', () => {
    // Decades run contiguously between the extremes, so 10-100us and 100-1000us are offered
    // without holding a single row
    const gappedRows = [row('Matmul', 1, 5), row('Conv2d', 2, 5000)];

    /** The options only exist while the MultiSelect popover is open, and render after its portal. */
    const openDeviceTimeSelect = async () => {
        await openMultiSelect(PERF_DURATION_BUCKET_FILTER_PLACEHOLDER);
        // The page's switches are checkboxes too, so wait for a bucket option specifically.
        await screen.findAllByRole('checkbox', { name: /µs/ }, WAIT_FOR_OPTIONS);
    };

    const getOption = (minUs: number, maxUs: number) =>
        screen.getByRole('checkbox', { name: formatDurationBucketRange(minUs, maxUs) });

    it('disables the buckets holding no rows and leaves the populated ones selectable', async () => {
        renderReport({ data: gappedRows });

        await openDeviceTimeSelect();

        expect(getOption(1, 10)).toBeEnabled();
        expect(getOption(10, 100)).toBeDisabled();
        expect(getOption(100, 1000)).toBeDisabled();
        expect(getOption(1000, 10000)).toBeEnabled();
    });

    it('does not filter on a click through a disabled bucket, which would empty the table', async () => {
        renderReport({ data: gappedRows });

        await openDeviceTimeSelect();
        fireEvent.click(getOption(10, 100));

        expect(getOption(10, 100)).not.toBeChecked();
        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(screen.getAllByText('Conv2d').length).toBeGreaterThan(0);
    });

    it('counts a comparison report towards a bucket, since the filter spans every dataset', async () => {
        renderReport({
            data: gappedRows,
            comparisonData: [[row('Matmul', 1, 5), row('Conv2d', 2, 50)]],
            comparisonReports: [COMPARISON_REPORT],
        });

        await openDeviceTimeSelect();

        expect(getOption(10, 100)).toBeEnabled();
        expect(getOption(100, 1000)).toBeDisabled();
    });
});

describe('PerformanceReport duration bucket tag', () => {
    // Clicking a histogram column applies the filter without touching the select, so the tag is
    // the only thing telling the user what is filtered — and the only way back out of it.
    it('names the selected bucket by its readable range rather than the stored minimum', () => {
        renderReport({
            data: [row('Matmul', 1, 5), row('Conv2d', 2, 500)],
            durationBucketFilterList: [1],
        });

        expect(screen.getByText(formatDurationBucketRange(1, 10))).toBeInTheDocument();
        expect(screen.getByRole('button', { name: REMOVE_TAG_LABEL })).toBeInTheDocument();
    });

    it('restores the rows the filter hid when its tag is removed', () => {
        renderReport({
            data: [row('Matmul', 1, 5), row('Conv2d', 2, 500)],
            durationBucketFilterList: [1],
        });

        expect(screen.queryByText('Conv2d')).not.toBeInTheDocument();

        fireEvent.click(screen.getByRole('button', { name: REMOVE_TAG_LABEL }));

        expect(screen.getAllByText('Conv2d').length).toBeGreaterThan(0);
        expect(screen.getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(screen.queryByText(formatDurationBucketRange(1, 10))).not.toBeInTheDocument();
    });
});

describe('PerformanceReport high dispatch banner', () => {
    const withGap = (tableRow: TypedPerfTableRow, opToOpGap: number) =>
        ({ ...tableRow, op_to_op_gap: opToOpGap, high_dispatch: true }) as TypedPerfTableRow;

    // Regression: the banner summarised the original report on every tab, so a comparison tab's
    // Slow icons and its "could save" figure came from different reports.
    it("summarises the active tab's report", () => {
        renderReport({
            data: [withGap(row('Matmul', 1, 2), 16.5)],
            comparisonData: [[withGap(row('Matmul', 1, 2), 26.5)]],
            comparisonReports: [COMPARISON_REPORT],
        });

        fireEvent.click(screen.getByLabelText('Highlight high dispatch ops'));

        // Each saving is the gap minus the 6.5 µs threshold.
        expect(screen.getByText(/could save 10 µs/)).toBeInTheDocument();

        fireEvent.click(screen.getByRole('tab', { name: COMPARISON_REPORT }));

        expect(screen.getByText(/could save 20 µs/)).toBeInTheDocument();
        expect(screen.queryByText(/could save 10 µs/)).not.toBeInTheDocument();
    });
});

describe('PerformanceReport usage events', () => {
    const optionEvent = (option: PerfTableOption) => ({
        event: EventLogEvent.PERF_TABLE_OPTION_TOGGLED,
        details: { perf_table_option: option },
    });
    const opCodeFilterEvent = {
        event: EventLogEvent.FILTER_USED,
        details: { filter_surface: FilterSurface.PERF_OP_CODE },
    };

    it('records nothing on mount, including when normalisation is reset without a comparison', () => {
        renderReport();

        expect(screen.getByLabelText('Normalise data')).toHaveProperty('checked', false);
        expect(recordEvent).not.toHaveBeenCalled();
    });

    it.each([
        ['Hide host ops', PerfTableOption.HIDE_HOST_OPS],
        ['Merge device rows', PerfTableOption.MERGE_DEVICES],
        ['Tracing mode', PerfTableOption.TRACING_MODE],
        ['Matmul optimization analysis', PerfTableOption.MATMUL_ADVICE],
        ['Highlight high dispatch ops', PerfTableOption.HIGHLIGHT_HIGH_DISPATCH],
    ])('records one toggle per click on %s, whichever way it is flipped', (label, option) => {
        renderReport();

        fireEvent.click(screen.getByLabelText(label));
        fireEvent.click(screen.getByLabelText(label));

        expect(recordEvent).toHaveBeenCalledTimes(2);
        expect(recordEvent).toHaveBeenNthCalledWith(1, optionEvent(option));
        expect(recordEvent).toHaveBeenNthCalledWith(2, optionEvent(option));
    });

    it('records the normalise switch when a comparison enables it', () => {
        renderReport({ comparisonReports: [COMPARISON_REPORT], comparisonData: [[row('Matmul')]] });

        fireEvent.click(screen.getByLabelText('Normalise data'));

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith(optionEvent(PerfTableOption.NORMALISE_DATA));
    });

    it('records the op-code search once however many keystrokes it takes, and never the query', () => {
        renderReport();
        const search = screen.getByPlaceholderText('Filter by operation name');

        fireEvent.change(search, { target: { value: 'M' } });
        fireEvent.change(search, { target: { value: 'Ma' } });
        fireEvent.change(search, { target: { value: '' } });
        fireEvent.change(search, { target: { value: 'Mat' } });

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith(opCodeFilterEvent);
        expect(JSON.stringify(recordEvent.mock.calls)).not.toContain('Mat');
    });

    it('records raw op codes picked from the list once per mount', async () => {
        renderReport({ data: [row('Matmul', 1), row('Conv2d', 2)] });

        await openMultiSelect('Select Op Codes...');
        fireEvent.click(await screen.findByRole('checkbox', { name: 'Matmul' }, WAIT_FOR_OPTIONS));
        fireEvent.click(await screen.findByRole('checkbox', { name: 'Conv2d' }, WAIT_FOR_OPTIONS));

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith(opCodeFilterEvent);
    });

    it('does not record raw op codes restored from the shared filter atom', () => {
        renderReport({ data: [row('Matmul', 1), row('Conv2d', 2)], chipFilters: { raw_op_code: ['Matmul'] } });

        expect(recordEvent).not.toHaveBeenCalled();
    });

    it('does not record removing the last restored raw op code, which leaves no filter', () => {
        renderReport({ data: [row('Matmul', 1), row('Conv2d', 2)], chipFilters: { raw_op_code: ['Matmul'] } });

        // The restored code is the field's only tag, so its remove button is the one to press.
        fireEvent.click(screen.getByRole('button', { name: 'Remove tag' }));

        expect(screen.getByPlaceholderText('Select Op Codes...')).toBeInTheDocument();
        expect(recordEvent).not.toHaveBeenCalled();
    });

    it('records removing one of several restored raw op codes, an edit that leaves a filter', () => {
        renderReport({
            data: [row('Matmul', 1), row('Conv2d', 2)],
            chipFilters: { raw_op_code: ['Matmul', 'Conv2d'] },
        });

        fireEvent.click(screen.getAllByRole('button', { name: 'Remove tag' })[0]);

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith(opCodeFilterEvent);
    });

    it('records adding a raw op code to a restored list, an edit that leaves a filter', async () => {
        renderReport({
            data: [row('Matmul', 1), row('Conv2d', 2), row('Softmax', 3)],
            chipFilters: { raw_op_code: ['Matmul', 'Conv2d'] },
        });

        // With tags in place the field shows no placeholder, so open it through the tags' own input.
        const tagInput = screen.getAllByRole('button', { name: 'Remove tag' })[0].closest(`.${Classes.TAG_INPUT}`);
        await openPopover(tagInput!.querySelector('input')!, WAIT_FOR_OPTIONS);
        fireEvent.click(await screen.findByRole('checkbox', { name: 'Softmax' }, WAIT_FOR_OPTIONS));

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith(opCodeFilterEvent);
    });

    it('counts the search and the raw op-code list as one filter', async () => {
        renderReport({ data: [row('Matmul', 1), row('Conv2d', 2)] });

        fireEvent.change(screen.getByPlaceholderText('Filter by operation name'), { target: { value: 'Mat' } });
        await openMultiSelect('Select Op Codes...');
        fireEvent.click(await screen.findByRole('checkbox', { name: 'Matmul' }, WAIT_FOR_OPTIONS));

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith(opCodeFilterEvent);
    });

    it('records the op-code filter again on a later visit', () => {
        const first = renderReport();
        fireEvent.change(screen.getByPlaceholderText('Filter by operation name'), { target: { value: 'Mat' } });
        first.unmount();

        renderReport();
        fireEvent.change(screen.getByPlaceholderText('Filter by operation name'), { target: { value: 'Conv' } });

        expect(recordEvent).toHaveBeenCalledTimes(2);
    });
});

describe('PerformanceReport stacked view grouped by source line', () => {
    const MODEL_TRACE = '  File "/m/models/model.py", line 42, in forward\n    y = ttnn.matmul(a, b)';
    const linkedRow = (opCode: string, id: number, op: number) => ({ ...row(opCode, id, 10), op }) as TypedPerfTableRow;
    const LINKED_ROWS = [linkedRow('Matmul', 1, 7), linkedRow('Softmax', 2, 7)];

    beforeEach(() => {
        (useOperationSummaries as Mock).mockReturnValue({
            data: [toOperationSummary({ id: 7, name: 'ttnn.matmul', stack_trace: MODEL_TRACE })],
            isLoading: false,
        });
    });

    const getSourceLineRows = () => screen.queryAllByTestId(TEST_IDS.PERF_SOURCE_LINE_ROW);
    // Merged devices: Total %, Source line, Device Time, Ops Count.
    const getOpsCountCell = (tableRow: HTMLElement) => tableRow.querySelectorAll('td')[3];

    // A list option's `li` carries the role; its anchor takes the click and the disabled state.
    const findGroupByItem = async (name: string) => {
        await openPopover(screen.getByRole('button', { name: 'Operation' }), WAIT_FOR_OPTIONS);
        const option = await screen.findByRole('option', { name }, WAIT_FOR_OPTIONS);

        return option.querySelector('a')!;
    };

    it('disables the option, with its reason, when no row is linked to an operation', async () => {
        renderReport({ stackedGroupBy: StackedGroupBy.OP });

        const item = await findGroupByItem('Source line');
        expect(item).toHaveAttribute('aria-disabled', 'true');

        fireEvent.mouseEnter(within(item).getByText('Source line'));

        expect(
            await screen.findByText('Needs a memory report linked to this performance report', {}, WAIT_FOR_OPTIONS),
        ).toBeInTheDocument();
    });

    it('disables the option, with its reason, when the linked memory report has no stack traces', async () => {
        (useOperationSummaries as Mock).mockReturnValue({
            data: [toOperationSummary({ id: 7, name: 'ttnn.matmul', stack_trace: null })],
            isLoading: false,
        });
        renderReport({ data: LINKED_ROWS, stackedGroupBy: StackedGroupBy.OP });

        const item = await findGroupByItem('Source line');
        expect(item).toHaveAttribute('aria-disabled', 'true');

        fireEvent.mouseEnter(within(item).getByText('Source line'));

        expect(
            await screen.findByText(
                'No stack trace in the linked memory report names a Python frame',
                {},
                WAIT_FOR_OPTIONS,
            ),
        ).toBeInTheDocument();
    });

    it('offers the option when the range holds only unlinked rows of a linked report', async () => {
        renderReport({ data: [row('Matmul')], stackedGroupBy: StackedGroupBy.OP, hasLinkedOperations: true });

        expect(await findGroupByItem('Source line')).not.toHaveAttribute('aria-disabled', 'true');
    });

    it('swaps in the source-line table when the option is chosen', async () => {
        renderReport({ data: LINKED_ROWS, stackedGroupBy: StackedGroupBy.OP });

        fireEvent.click(await findGroupByItem('Source line'));

        expect(await screen.findByTestId(TEST_IDS.PERF_SOURCE_LINE_TABLE)).toBeInTheDocument();
        expect(getSourceLineRows()).toHaveLength(1);
        expect(getSourceLineRows()[0]).toHaveTextContent('model.py:42');
    });

    it('shows the skeleton, not an empty-table reason, while the operations list loads', () => {
        (useOperationSummaries as Mock).mockReturnValue({ data: undefined, isLoading: true });
        renderReport({ data: LINKED_ROWS, stackedGroupBy: StackedGroupBy.SOURCE_LINE });

        expect(screen.getByTestId(TEST_IDS.PERF_TABLE_SKELETON)).toBeInTheDocument();
    });

    it('explains an empty table when Source line stays selected and no trace names a Python frame', () => {
        (useOperationSummaries as Mock).mockReturnValue({
            data: [toOperationSummary({ id: 7, name: 'ttnn.matmul', stack_trace: '#0 0x7f in ttnn::run()' })],
            isLoading: false,
        });
        renderReport({ data: LINKED_ROWS, stackedGroupBy: StackedGroupBy.SOURCE_LINE });

        expect(screen.getByText('No stack trace in the linked memory report names a Python frame')).toBeInTheDocument();
    });

    it('explains an empty table when Source line stays selected without a link', () => {
        renderReport({ stackedGroupBy: StackedGroupBy.SOURCE_LINE });

        expect(screen.getByText('Needs a memory report linked to this performance report')).toBeInTheDocument();
    });

    it("ignores the Standard view's hidden filters", () => {
        renderReport({
            data: LINKED_ROWS,
            stackedGroupBy: StackedGroupBy.SOURCE_LINE,
            chipFilters: { buffer_type: [BufferType.L1] },
        });

        expect(getSourceLineRows()).toHaveLength(1);
        expect(getOpsCountCell(getSourceLineRows()[0])).toHaveTextContent(/^2$/);
    });

    it('ignores a raw op-code selection and disables its control', () => {
        renderReport({
            data: LINKED_ROWS,
            stackedGroupBy: StackedGroupBy.SOURCE_LINE,
            chipFilters: { raw_op_code: ['Softmax'] },
        });

        expect(getSourceLineRows()).toHaveLength(1);
        expect(getOpsCountCell(getSourceLineRows()[0])).toHaveTextContent(/^2$/);
        expect(document.querySelector(`.${Classes.TAG_INPUT}.${Classes.DISABLED}`)).toHaveTextContent('Softmax');
    });

    it('filters lines by file or function after grouping', () => {
        renderReport({ data: LINKED_ROWS, stackedGroupBy: StackedGroupBy.SOURCE_LINE });

        fireEvent.change(screen.getByPlaceholderText('Filter by file or function'), { target: { value: 'forw' } });
        expect(getSourceLineRows()).toHaveLength(1);

        fireEvent.change(screen.getByPlaceholderText('Filter by file or function'), { target: { value: 'nothing' } });
        expect(getSourceLineRows()).toHaveLength(0);
    });

    it("keeps a filtered line's share of the whole range", () => {
        (useOperationSummaries as Mock).mockReturnValue({
            data: [
                toOperationSummary({ id: 7, name: 'ttnn.matmul', stack_trace: MODEL_TRACE }),
                toOperationSummary({
                    id: 8,
                    name: 'ttnn.softmax',
                    stack_trace: '  File "/m/models/head.py", line 7, in head\n    y = ttnn.softmax(a)',
                }),
            ],
            isLoading: false,
        });
        renderReport({
            data: [linkedRow('Matmul', 1, 7), linkedRow('Softmax', 2, 8)],
            stackedGroupBy: StackedGroupBy.SOURCE_LINE,
        });

        fireEvent.change(screen.getByPlaceholderText('Filter by file or function'), { target: { value: 'head' } });

        expect(getSourceLineRows()).toHaveLength(1);
        // Re-scaling the filtered lines would read 100% in both.
        expect(getSourceLineRows()[0].querySelector('td')?.textContent).toBe('50%');
        expect(document.querySelector('tfoot td')?.textContent).toBe('50%');
    });

    it('shows a notice instead of a table on a comparison tab', () => {
        renderReport({
            data: LINKED_ROWS,
            stackedGroupBy: StackedGroupBy.SOURCE_LINE,
            comparisonData: [[row('Matmul')]],
            comparisonReports: [COMPARISON_REPORT],
        });

        fireEvent.click(screen.getByRole('tab', { name: COMPARISON_REPORT }));

        expect(screen.getByTestId(TEST_IDS.PERF_SOURCE_LINE_COMPARISON_NOTICE)).toBeInTheDocument();
    });
});

describe('PerformanceReport stacked footer', () => {
    const getTotalPercent = () => document.querySelector('tfoot td')?.textContent;

    it("gives a filtered row's share of the whole report, not of the rows left", () => {
        renderReport({
            stackedGroupBy: StackedGroupBy.OP,
            data: [row('Matmul'), row('Softmax', 2)],
            stackedData: [stackedRow('Matmul', 75, 75), stackedRow('Softmax', 25, 25)],
            chipFilters: { raw_op_code: ['Softmax'] },
        });

        expect(getTotalPercent()).toBe('25%');
    });

    it("reads a comparison tab's rows against its own report's total", () => {
        renderReport({
            stackedGroupBy: StackedGroupBy.OP,
            stackedData: [stackedRow('Matmul', 200, 100)],
            comparisonData: [[row('Matmul')]],
            comparisonStackedData: [[stackedRow('Matmul', 100, 100)]],
            comparisonReports: [COMPARISON_REPORT],
        });

        fireEvent.click(screen.getByRole('tab', { name: COMPARISON_REPORT }));

        // The active report's total would read 50%.
        expect(getTotalPercent()).toBe('100%');
    });
});
