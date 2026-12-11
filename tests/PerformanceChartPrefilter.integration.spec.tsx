// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Mock, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { getPlotInstances, resetPlotPropsCapture } from './mocks/plotComponent';
import Performance from '../src/routes/Performance';
import { OpType } from '../src/definitions/Performance';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { PERF_CHART_TRANSPARENT } from '../src/definitions/PlotConfigurations';
import {
    useGetNPEManifest,
    useL1PressureByOperation,
    useOpToPerfIdFiltered,
    useOperationSummaries,
    usePerfComparisonCandidates,
    usePerfMeta,
    usePerfMetas,
    usePerformanceComparisonReport,
    usePerformanceRange,
    usePerformanceReport,
} from '../src/hooks/useAPI';
import { L1PressureStatus } from '../src/model/L1Pressure';
import { TEST_IDS } from '../src/definitions/TestIds';
import { PERF_CHART_LABELS, PerfChartId, getPerfChartOpCodePickerName } from '../src/definitions/PerformanceCharts';
import { PERF_DURATION_BUCKET_GROUP_LABEL } from '../src/definitions/PerfDurationHistogram';
import {
    activePerformanceReportAtom,
    comparisonPerformanceReportListAtom,
    selectedPerformanceRangeAtom,
} from '../src/store/app';
import { setUpScrollResetMocks } from './helpers/mockScrollReset';
import { TestProviders } from './helpers/TestProviders';

// jsdom lays nothing out, so render every row of the virtualised perf table.
vi.mock('@tanstack/react-virtual', () => import('./helpers/virtualizerRendersAllRows'));

vi.mock('../src/hooks/useAPI.tsx', () => ({
    useGetNPEManifest: vi.fn(),
    useL1PressureByOperation: vi.fn(),
    useOpToPerfIdFiltered: vi.fn(),
    useOpToPerfIdForPerfTable: vi.fn(() => []),
    useOperationSummaries: vi.fn(),
    useOperationDetailQuery: vi.fn(() => ({ data: undefined })),
    useAllocationFailureDetails: vi.fn(() => ({ data: undefined })),
    useDramFallbackMap: vi.fn(() => ({ data: undefined })),
    usePerfComparisonCandidates: vi.fn(),
    usePerfMeta: vi.fn(),
    usePerfMetas: vi.fn(),
    usePerformanceComparisonReport: vi.fn(),
    usePerformanceRange: vi.fn(),
    usePerformanceReport: vi.fn(),
}));

vi.mock('../src/functions/getServerConfig', () => ({
    default: () => ({ SERVER_MODE: true }),
    isFlagEnabled: (value: unknown) => value === true || value === 'true' || value === '1',
}));

const row = (opCode: string, id: number, deviceTime = 10): TypedPerfTableRow =>
    ({
        op_type: OpType.DEVICE_OP,
        op_code: opCode,
        raw_op_code: opCode,
        device_time: deviceTime,
        advice: [],
        bound: null,
        isFirstHashOccurrence: true,
        id,
    }) as unknown as TypedPerfTableRow;

// Only the duration histogram wires annotation clicks, so this identifies it among the charts
const getHistogramInstances = () =>
    getPlotInstances().filter((instance) => typeof instance.onClickAnnotation === 'function');

const getHistogramLayout = () => getHistogramInstances().at(-1)?.layout as { annotations?: unknown[] } | undefined;

afterEach(() => {
    cleanup();
    resetPlotPropsCapture();
});

beforeEach(() => {
    setUpScrollResetMocks();

    (usePerformanceReport as Mock).mockReturnValue({
        data: {
            report: [row('Matmul', 1), row('Conv2d', 2)],
            stacked_report: [],
            signposts: [],
        },
        isLoading: false,
        error: null,
    });
    (usePerformanceComparisonReport as Mock).mockReturnValue({ data: [] });
    (usePerformanceRange as Mock).mockReturnValue([1, 2]);
    (usePerfComparisonCandidates as Mock).mockReturnValue({ data: { directory: '/reports', reports: [] } });
    (useGetNPEManifest as Mock).mockReturnValue({ data: [], error: null });
    (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
    (useOperationSummaries as Mock).mockReturnValue({ data: [] });
    (usePerfMeta as Mock).mockReturnValue({ data: null, isLoading: false });
    (usePerfMetas as Mock).mockReturnValue([]);
    (useL1PressureByOperation as Mock).mockReturnValue({ status: L1PressureStatus.Unavailable, data: null });
});

describe('Performance chart prefilter integration', () => {
    it('clicking an operation chart point switches to table tab and filters rows', async () => {
        render(
            <TestProviders
                initialAtomValues={[
                    [activePerformanceReportAtom, { path: '/reports/report-a', reportName: 'report-a' }],
                    [selectedPerformanceRangeAtom, [1, 2]],
                ]}
            >
                <Performance />
            </TestProviders>,
        );

        fireEvent.click(screen.getByRole('tab', { name: 'Charts' }));

        await waitFor(() => {
            expect(screen.getByRole('tab', { name: 'Table', selected: false })).toBeInTheDocument();
        });

        const onClick = getPlotInstances().find((instance) => typeof instance.onClick === 'function')?.onClick as
            | ((event: { points: { customdata?: unknown }[] }) => void)
            | undefined;
        expect(onClick).toBeDefined();

        onClick?.({ points: [{ customdata: 'Matmul' }] } as never);

        await waitFor(() => {
            expect(screen.getByRole('tab', { name: 'Table', selected: true })).toBeInTheDocument();
        });

        const table = screen.getByRole('table');
        expect(within(table).getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(within(table).queryByText('Conv2d')).not.toBeInTheDocument();
        expect(screen.queryByTestId(TEST_IDS.PERF_TABLE_SKELETON)).not.toBeInTheDocument();
        expect(screen.getByRole('tab', { name: 'Charts', selected: false })).toBeInTheDocument();
        expect(screen.getByRole('tab', { name: 'Table', selected: true })).toBeInTheDocument();
        // A plot click takes no focus, so there was none in the Charts panel to rescue
        expect(screen.getByRole('tab', { name: 'Table', selected: true })).not.toHaveFocus();
    });

    it('clicking an operation types pie slice switches to table tab and filters rows', async () => {
        render(
            <TestProviders
                initialAtomValues={[
                    [activePerformanceReportAtom, { path: '/reports/report-a', reportName: 'report-a' }],
                    [selectedPerformanceRangeAtom, [1, 2]],
                ]}
            >
                <Performance />
            </TestProviders>,
        );

        fireEvent.click(screen.getByRole('tab', { name: 'Charts' }));

        await waitFor(() => {
            expect(
                getPlotInstances().some((instance) => (instance.data as { type?: string }[])?.[0]?.type === 'pie'),
            ).toBe(true);
        });

        const opTypesOnClick = getPlotInstances().find(
            (instance) =>
                Array.isArray(instance.data) &&
                (instance.data as { type?: string }[])[0]?.type === 'pie' &&
                typeof instance.onClick === 'function',
        )?.onClick as ((event: { points: { customdata?: unknown; label?: string }[] }) => void) | undefined;
        expect(opTypesOnClick).toBeDefined();

        opTypesOnClick?.({ points: [{ customdata: 'Conv2d', label: 'Conv2d' }] } as never);

        await waitFor(() => {
            expect(screen.getByRole('tab', { name: 'Table', selected: true })).toBeInTheDocument();
        });

        const table = screen.getByRole('table');
        expect(within(table).getAllByText('Conv2d').length).toBeGreaterThan(0);
        expect(within(table).queryByText('Matmul')).not.toBeInTheDocument();
    });

    it('clicking a duration bucket control switches to table tab and filters rows', async () => {
        // Straddling three decades so the clicked bucket is not the only one the histogram draws
        (usePerformanceReport as Mock).mockReturnValue({
            data: {
                report: [row('Matmul', 1, 5), row('Conv2d', 2, 500)],
                stacked_report: [],
                signposts: [],
            },
            isLoading: false,
            error: null,
        });

        render(
            <TestProviders
                initialAtomValues={[
                    [activePerformanceReportAtom, { path: '/reports/report-a', reportName: 'report-a' }],
                    [selectedPerformanceRangeAtom, [1, 2]],
                ]}
            >
                <Performance />
            </TestProviders>,
        );

        fireEvent.click(screen.getByRole('tab', { name: 'Charts' }));

        await waitFor(() => {
            expect(getHistogramLayout()?.annotations).toHaveLength(3);
        });

        const onClickAnnotation = getHistogramInstances().at(-1)?.onClickAnnotation as
            | ((event: { index: number }) => void)
            | undefined;

        onClickAnnotation?.({ index: 0 });

        await waitFor(() => {
            expect(screen.getByRole('tab', { name: 'Table', selected: true })).toBeInTheDocument();
        });

        const table = screen.getByRole('table');
        expect(within(table).getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(within(table).queryByText('Conv2d')).not.toBeInTheDocument();

        // The histogram bins pre-duration-filter rows, so returning shows every column with one filled
        fireEvent.click(screen.getByRole('tab', { name: 'Charts' }));

        await waitFor(() => {
            expect(getHistogramLayout()?.annotations).toHaveLength(3);
        });

        const annotations = getHistogramLayout()?.annotations as { bgcolor?: string }[];
        expect(annotations.map((annotation) => annotation.bgcolor !== PERF_CHART_TRANSPARENT)).toEqual([
            true,
            false,
            false,
        ]);
    });

    it('choosing an operation from a chart picker switches to table tab and filters rows, without a pointer', async () => {
        render(
            <TestProviders
                initialAtomValues={[
                    [activePerformanceReportAtom, { path: '/reports/report-a', reportName: 'report-a' }],
                    [selectedPerformanceRangeAtom, [1, 2]],
                ]}
            >
                <Performance />
            </TestProviders>,
        );

        fireEvent.click(screen.getByRole('tab', { name: 'Charts' }));

        // Every op code chart carries a picker under the same label, so scope to one chart's frame
        const opCountChart = await waitFor(() => {
            const frame = document.getElementById(PerfChartId.OpCountVsRuntime);
            expect(frame).not.toBeNull();
            return frame as HTMLElement;
        });

        fireEvent.click(
            within(opCountChart).getByRole('button', {
                name: getPerfChartOpCodePickerName(PERF_CHART_LABELS[PerfChartId.OpCountVsRuntime]),
            }),
        );

        const input = await screen.findByRole('combobox');
        // A keyboard user types in the picker's query input, which Blueprint portals out of the Charts panel
        input.focus();
        fireEvent.change(input, { target: { value: 'conv' } });
        fireEvent.keyDown(input, { key: 'Enter' });
        fireEvent.keyUp(input, { key: 'Enter' });

        await waitFor(() => {
            expect(screen.getByRole('tab', { name: 'Table', selected: true })).toBeInTheDocument();
        });

        // The control that was activated unmounts with the Charts panel, so focus must land somewhere named
        expect(screen.getByRole('tab', { name: 'Table', selected: true })).toHaveFocus();

        const table = screen.getByRole('table');
        expect(within(table).getAllByText('Conv2d').length).toBeGreaterThan(0);
        expect(within(table).queryByText('Matmul')).not.toBeInTheDocument();
    });

    it('activating a duration bucket button switches to table tab, filters rows, and shows as pressed on return', async () => {
        (usePerformanceReport as Mock).mockReturnValue({
            data: {
                report: [row('Matmul', 1, 5), row('Conv2d', 2, 500)],
                stacked_report: [],
                signposts: [],
            },
            isLoading: false,
            error: null,
        });

        render(
            <TestProviders
                initialAtomValues={[
                    [activePerformanceReportAtom, { path: '/reports/report-a', reportName: 'report-a' }],
                    [selectedPerformanceRangeAtom, [1, 2]],
                ]}
            >
                <Performance />
            </TestProviders>,
        );

        fireEvent.click(screen.getByRole('tab', { name: 'Charts' }));

        const getBucketButtons = () =>
            within(screen.getByRole('group', { name: PERF_DURATION_BUCKET_GROUP_LABEL })).getAllByRole('button');

        await waitFor(() => {
            expect(getBucketButtons()).toHaveLength(3);
        });

        // A keyboard user activates the button it has focused
        getBucketButtons()[0].focus();
        fireEvent.click(getBucketButtons()[0]);

        await waitFor(() => {
            expect(screen.getByRole('tab', { name: 'Table', selected: true })).toBeInTheDocument();
        });

        // The control that was activated unmounts with the Charts panel, so focus must land somewhere named
        expect(screen.getByRole('tab', { name: 'Table', selected: true })).toHaveFocus();

        const table = screen.getByRole('table');
        expect(within(table).getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(within(table).queryByText('Conv2d')).not.toBeInTheDocument();

        fireEvent.click(screen.getByRole('tab', { name: 'Charts' }));

        await waitFor(() => {
            expect(getBucketButtons().map((button) => button.getAttribute('aria-pressed'))).toEqual([
                'true',
                'false',
                'false',
            ]);
        });
    });

    it('plots the active report only, yet filters every dataset, when a comparison report is loaded', async () => {
        (usePerformanceReport as Mock).mockReturnValue({
            data: {
                report: [row('Matmul', 1, 5), row('Conv2d', 2, 50)],
                stacked_report: [],
                signposts: [],
            },
            isLoading: false,
            error: null,
        });
        // Reaches two decades the active report never does, so the table offers buckets the chart omits
        (usePerformanceComparisonReport as Mock).mockReturnValue({
            data: [{ report: [row('Matmul', 1, 5), row('Conv2d', 2, 5000)], stacked_report: [] }],
            isLoading: false,
        });

        render(
            <TestProviders
                initialAtomValues={[
                    [activePerformanceReportAtom, { path: '/reports/report-a', reportName: 'report-a' }],
                    [comparisonPerformanceReportListAtom, ['report-b']],
                    [selectedPerformanceRangeAtom, [1, 2]],
                ]}
            >
                <Performance />
            </TestProviders>,
        );

        fireEvent.click(screen.getByRole('tab', { name: 'Charts' }));

        // Two columns, not four: the histogram bins the active report even though the table's
        // options span both. Widening it here would let a click name a decade the table cannot
        // offer, which the stale-selection prune would then discard on arrival.
        await waitFor(() => {
            expect(getHistogramLayout()?.annotations).toHaveLength(2);
        });

        const onClickAnnotation = getHistogramInstances().at(-1)?.onClickAnnotation as
            | ((event: { index: number }) => void)
            | undefined;

        onClickAnnotation?.({ index: 0 });

        await waitFor(() => {
            expect(screen.getByRole('tab', { name: 'Table', selected: true })).toBeInTheDocument();
        });

        // The selection reaches the table intact, and the mask drops the index no dataset matches
        const table = screen.getByRole('table');
        expect(within(table).getAllByText('Matmul').length).toBeGreaterThan(0);
        expect(within(table).queryByText('Conv2d')).not.toBeInTheDocument();
    });
});
