// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { Mock, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import DeviceOperationUtilization from '../src/components/operation-details/DeviceOperationUtilization';
import PerfTable from '../src/components/performance/PerfTable';
import { DeviceArchitecture } from '../src/definitions/DeviceArchitecture';
import Endpoints from '../src/definitions/Endpoints';
import { DrilldownTarget, EventLogEvent } from '../src/definitions/EventLogEvent';
import {
    HARDWARE_COUNTER_UNIT_LABELS,
    HardwareCounterAbsence,
    HardwareCounterFamily,
    HardwareCounterMeasure,
    HardwareCounterUnit,
} from '../src/definitions/HardwareCounters';
import { BoundType } from '../src/definitions/PerfTable';
import { OpType } from '../src/definitions/Performance';
import { ReportFolder } from '../src/definitions/Reports';
import { TEST_IDS } from '../src/definitions/TestIds';
import { DEFAULT_MAX_CORES } from '../src/functions/getCoreCount';
import { useGetNPEManifest, useOpToPerfIdFiltered, useOperationSummaries, usePerfMeta } from '../src/hooks/useAPI';
import axiosInstance from '../src/libs/axiosInstance';
import {
    HardwareCounterReading,
    HardwareCounterUnitReading,
    OperationHardwareCounters,
} from '../src/model/HardwareCounters';
import { TypedPerfTableRow, signpostRowDefaults } from '../src/model/PerfTable';
import { activePerformanceReportAtom, mergeDevicesAtom } from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';
import { INPUT_STARVED_STALLS, NO_COMPUTE_KERNEL_STALLS, UNRECORDED_STALLS } from './helpers/pipelineStallFixtures';
import { openPopover } from './helpers/testForPortal';

const { recordEvent } = vi.hoisted(() => ({ recordEvent: vi.fn() }));

// jsdom lays nothing out, so render every row of the virtualised perf table.
vi.mock('@tanstack/react-virtual', () => import('./helpers/virtualizerRendersAllRows'));

vi.mock('../src/functions/recordEvent', () => ({ default: recordEvent }));

// The counters route is mocked here, so the panel reads it through the real hook.
vi.mock('../src/libs/axiosInstance', () => ({
    default: { get: vi.fn() },
    getOrCreateInstanceId: () => 'test-instance',
}));

vi.mock('../src/hooks/useAPI.tsx', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../src/hooks/useAPI')>()),
    useGetNPEManifest: vi.fn(),
    useOpToPerfIdFiltered: vi.fn(),
    useOperationSummaries: vi.fn(),
    useOperationDetailQuery: vi.fn(() => ({ data: undefined })),
    usePerfMeta: vi.fn(),
}));

const ACTIVE_REPORT: ReportFolder = { path: '/reports/report-a', reportName: 'report-a' };

const perfRow = (id: number | null, rawOpCode: string, overrides: Partial<TypedPerfTableRow> = {}): TypedPerfTableRow =>
    ({
        id,
        op_type: OpType.DEVICE_OP,
        op_code: rawOpCode,
        raw_op_code: rawOpCode,
        advice: [],
        bound: null,
        isFirstHashOccurrence: true,
        ...overrides,
    }) as unknown as TypedPerfTableRow;

const matmul = perfRow(1, 'Matmul');
const concat = perfRow(2, 'Concat');
const hostOp = perfRow(3, 'ttnn.from_torch', { op_type: OpType.CPU_OP, bound: BoundType.HOST });
const signpost = {
    ...signpostRowDefaults,
    id: 4,
    op_code: '---SIGNPOST---',
    raw_op_code: '---SIGNPOST---',
} as unknown as TypedPerfTableRow;

const unit = (
    unitKey: HardwareCounterUnit,
    family: HardwareCounterFamily,
    label: string,
    [min, avg, max]: [number, number, number],
): HardwareCounterUnitReading => ({
    unit: unitKey,
    family,
    label,
    measure: HardwareCounterMeasure.PERCENT,
    min,
    median: avg,
    max,
    avg,
    absence: null,
    fill_hint: null,
});

const FPU_FILL_HINT = 'filled when the capture ran with --profiler-capture-perf-counters=fpu';
const FPU = unit(HardwareCounterUnit.FPU, HardwareCounterFamily.COMPUTE, 'FPU Util', [8.879, 9.396, 9.887]);

// A matmul's row on device 1, as the route answers a capture of fpu and pack.
const MATMUL_COUNTERS: OperationHardwareCounters = {
    perf_id: 1,
    has_counters: true,
    op_has_counters: true,
    architecture: DeviceArchitecture.BLACKHOLE,
    device_id: 1,
    has_compute_kernel: true,
    units: [FPU, unit(HardwareCounterUnit.PACKER, HardwareCounterFamily.PACK, 'Packer Utilization', [7.5, 8, 8.5])],
    full_grid: [{ unit: HardwareCounterUnit.FPU, column: 'Avg FPU util on full grid (%)', value: 5.994 }],
    families: [{ family: HardwareCounterFamily.COMPUTE, captured: true, fill_hint: FPU_FILL_HINT, metrics: [FPU] }],
    performance_model: { fpu_util: 6.251 },
    stalls: INPUT_STARVED_STALLS,
};

const withoutValues = <T extends HardwareCounterReading>(reading: T): T => ({
    ...reading,
    min: null,
    median: null,
    max: null,
    avg: null,
    absence: HardwareCounterAbsence.NO_VALUE,
});

// A concat's row: no compute kernel, so the capture's every counter reads no value.
const CONCAT_COUNTERS: OperationHardwareCounters = {
    ...MATMUL_COUNTERS,
    perf_id: 2,
    op_has_counters: false,
    has_compute_kernel: false,
    units: MATMUL_COUNTERS.units.map(withoutValues),
    full_grid: MATMUL_COUNTERS.full_grid.map((grid) => ({ ...grid, value: null })),
    families: MATMUL_COUNTERS.families.map((family) => ({ ...family, metrics: family.metrics.map(withoutValues) })),
    performance_model: { fpu_util: null },
    stalls: NO_COMPUTE_KERNEL_STALLS,
};

// A compute op whose counters were never recorded, as when the profiler's buffer filled.
const UNRECORDED_COUNTERS: OperationHardwareCounters = {
    ...CONCAT_COUNTERS,
    has_compute_kernel: true,
    stalls: UNRECORDED_STALLS,
};

// Answers the counters route for these rows, and refuses any other.
const answerCounters = (countersByPerfId: Record<number, OperationHardwareCounters>) => {
    (axiosInstance.get as Mock).mockImplementation((url: string) => {
        const perfId = Number(url.split('/').at(-1));
        const counters = countersByPerfId[perfId];

        return counters
            ? Promise.resolve({ data: counters })
            : Promise.reject(new Error(`No performance row ${perfId}.`));
    });
};

interface RenderTableOptions {
    hasActiveReportCounters?: boolean;
    isActiveReportMultiDevice?: boolean;
    mergeDevices?: boolean;
    comparisonData?: TypedPerfTableRow[][];
    activeReportComparisonIndex?: number | null;
}

const renderTable = (
    rows: TypedPerfTableRow[],
    {
        hasActiveReportCounters = true,
        isActiveReportMultiDevice = false,
        mergeDevices = true,
        comparisonData = [],
        activeReportComparisonIndex = null,
    }: RenderTableOptions = {},
) =>
    render(
        <TestProviders
            initialAtomValues={[
                [activePerformanceReportAtom, ACTIVE_REPORT],
                [mergeDevicesAtom, mergeDevices],
            ]}
        >
            <PerfTable
                data={rows}
                comparisonData={comparisonData}
                filters={null}
                provideMatmulAdvice={false}
                hiliteHighDispatch={false}
                reportFolderName={ACTIVE_REPORT.reportName}
                maxCores={DEFAULT_MAX_CORES}
                activeReportComparisonIndex={activeReportComparisonIndex}
                hasActiveReportCounters={hasActiveReportCounters}
                isActiveReportMultiDevice={isActiveReportMultiDevice}
            />
        </TestProviders>,
    );

const countersTrigger = (opCode: string) => screen.getByRole('button', { name: `Hardware counters for ${opCode}` });

const countersTriggers = () => screen.queryAllByTestId(TEST_IDS.PERF_HARDWARE_COUNTER_TRIGGER);

const triggerRows = () => countersTriggers().map((trigger) => trigger.closest('tr')!);

const findPanel = () => screen.findByTestId(TEST_IDS.HARDWARE_COUNTER_PANEL);

const showStalls = async () => {
    fireEvent.click(screen.getByRole('tab', { name: 'Stalls' }));

    return screen.findByTestId(TEST_IDS.PIPELINE_STALLS);
};

// React numbers each `useId` by mount order, so two mounts of one panel differ only in those ids.
const getMarkup = (element: HTMLElement) => element.outerHTML.replace(/:r[0-9a-z]+:/g, ':id:');

// Both tabs of the open panel, as markup.
const readPanel = async () => {
    const utilization = getMarkup(await findPanel());
    await showStalls();

    return { utilization, stalls: getMarkup(await findPanel()) };
};

// A figure that reads as a measured zero, which a row without counters must never show.
const ZERO_FIGURE = /(^|[^\d.])0(\.0+)?%/;

afterEach(cleanup);

beforeEach(() => {
    recordEvent.mockClear();
    vi.mocked(axiosInstance.get).mockReset();
    (useGetNPEManifest as Mock).mockReturnValue({ data: [], error: null });
    // No memory report is linked, so the tensor drawer is unavailable.
    (useOpToPerfIdFiltered as Mock).mockReturnValue([]);
    (useOperationSummaries as Mock).mockReturnValue({ data: [] });
    (usePerfMeta as Mock).mockReturnValue({ data: null, isLoading: false });
});

describe("Performance table rows' hardware counters", () => {
    it("opens an op's counters from its row with only a performance report loaded, fetching them on opening", async () => {
        answerCounters({ [matmul.id!]: MATMUL_COUNTERS });
        renderTable([matmul]);

        expect(screen.getByTestId(TEST_IDS.PERF_TENSOR_DRAWER_OPEN_BUTTON)).toBeDisabled();
        expect(axiosInstance.get).not.toHaveBeenCalled();

        await openPopover(countersTrigger('Matmul'));
        const panel = await findPanel();

        expect(
            within(panel).getByTestId(`${TEST_IDS.HARDWARE_COUNTER_UNIT}-${HardwareCounterUnit.FPU}`),
        ).toHaveAccessibleName(
            `${HARDWARE_COUNTER_UNIT_LABELS[HardwareCounterUnit.FPU]}: 9.4% average, 8.9%–9.9% across cores`,
        );
        expect(within(panel).queryByTestId(TEST_IDS.HARDWARE_COUNTER_DEVICE)).toBeNull();
        expect(axiosInstance.get).toHaveBeenCalledExactlyOnceWith(`${Endpoints.PERFORMANCE_COUNTERS}/${matmul.id}`, {
            params: { name: ACTIVE_REPORT.reportName },
        });
    });

    it('shows the panel the Counters popover in operation details shows for the same op', async () => {
        answerCounters({ [matmul.id!]: MATMUL_COUNTERS });
        const { unmount } = render(
            <TestProviders initialAtomValues={[[activePerformanceReportAtom, ACTIVE_REPORT]]}>
                <DeviceOperationUtilization perfId={matmul.id} />
            </TestProviders>,
        );

        await openPopover(screen.getByTestId(TEST_IDS.HARDWARE_COUNTER_TRIGGER));
        const popoverPanel = await readPanel();
        unmount();

        expect(popoverPanel.utilization).toContain(`${TEST_IDS.HARDWARE_COUNTER_UNIT}-${HardwareCounterUnit.FPU}`);
        expect(popoverPanel.stalls).toContain(TEST_IDS.PIPELINE_STALL_SUMMARY);

        renderTable([matmul]);
        await openPopover(countersTrigger('Matmul'));

        expect(await readPanel()).toEqual(popoverPanel);
    });

    it.each([
        { view: 'merged', mergeDevices: true, mergeCaption: true },
        { view: 'unmerged', mergeDevices: false, mergeCaption: false },
    ])(
        'names the device on a report of several devices, saying how a merge picks it only when $view',
        async ({ mergeDevices, mergeCaption }) => {
            answerCounters({ [matmul.id!]: MATMUL_COUNTERS });
            renderTable([matmul], { isActiveReportMultiDevice: true, mergeDevices });

            await openPopover(countersTrigger('Matmul'));
            const panel = await findPanel();
            const caption = within(panel).getByText(/Each bar/);

            expect(within(panel).getByTestId(TEST_IDS.HARDWARE_COUNTER_DEVICE)).toHaveTextContent('Device 1');
            expect(caption).toHaveTextContent('across the cores of device 1');
            expect(caption.textContent?.includes('the device with the longest kernel duration')).toBe(mergeCaption);

            await showStalls();

            expect(within(panel).getByTestId(TEST_IDS.HARDWARE_COUNTER_DEVICE)).toHaveTextContent('Device 1');
        },
    );

    it.each([
        {
            reason: 'no compute kernel',
            counters: CONCAT_COUNTERS,
            note: 'No counters for this operation: it has no compute kernel',
            stallsNoteId: TEST_IDS.PIPELINE_STALL_NOTE,
            stallsNote: 'No stall figures: this operation has no compute kernel',
        },
        {
            reason: 'nothing recorded',
            counters: UNRECORDED_COUNTERS,
            note: 'No counters were recorded for this operation.',
            stallsNoteId: TEST_IDS.PIPELINE_STALL_COUNTERS_EMPTY,
            stallsNote: 'No counters were recorded for this operation.',
        },
    ])(
        'says why a row has no counters when it has $reason, and shows no figure for them',
        async ({ counters, note, stallsNoteId, stallsNote }) => {
            answerCounters({ [concat.id!]: counters });
            renderTable([concat]);

            await openPopover(countersTrigger('Concat'));
            const panel = await findPanel();

            expect(within(panel).getByTestId(TEST_IDS.HARDWARE_COUNTER_NOTE)).toHaveTextContent(note);
            expect(
                within(panel).queryByTestId(`${TEST_IDS.HARDWARE_COUNTER_UNIT}-${HardwareCounterUnit.FPU}`),
            ).toBeNull();
            expect(panel.textContent).not.toMatch(ZERO_FIGURE);

            await showStalls();

            expect(within(panel).getByTestId(stallsNoteId)).toHaveTextContent(stallsNote);
            expect(panel.textContent).not.toMatch(ZERO_FIGURE);
        },
    );

    it("puts no trigger on a placeholder for a missing op, even one carrying another report's id", () => {
        const placeholderWithoutId = perfRow(null, 'MISSING - Conv2d');
        const placeholderWithOtherId = perfRow(7, 'MISSING - Softmax');

        renderTable([matmul, placeholderWithoutId, placeholderWithOtherId, concat]);

        expect(countersTriggers().map((trigger) => trigger.getAttribute('aria-label'))).toEqual([
            'Hardware counters for Matmul',
            'Hardware counters for Concat',
        ]);
    });

    it('puts no trigger on a signpost or a host op, which run no kernel to count', () => {
        renderTable([signpost, hostOp, matmul]);

        expect(triggerRows()).toEqual([countersTrigger('Matmul').closest('tr')]);
    });

    it('offers no trigger on a report without hardware counters, and names the column for the tensor drawer alone', () => {
        renderTable([matmul], { hasActiveReportCounters: false });

        expect(countersTriggers()).toEqual([]);
        expect(screen.getAllByRole('columnheader')[0]).toHaveAccessibleName('Tensor details');
    });

    it('names the leading column for both of its triggers on a report with counters', () => {
        renderTable([matmul]);

        expect(screen.getAllByRole('columnheader')[0]).toHaveAccessibleName('Tensor details and hardware counters');
    });

    it('records each opening as a hardware counters drilldown, and a close as nothing', async () => {
        answerCounters({ [matmul.id!]: MATMUL_COUNTERS });
        renderTable([matmul]);
        const trigger = countersTrigger('Matmul');

        await openPopover(trigger);

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith({
            event: EventLogEvent.DRILLDOWN_OPENED,
            details: { drilldown_target: DrilldownTarget.HARDWARE_COUNTERS },
        });

        // Blueprint ignores a synthetic click on its open trigger, so close it from outside as a user can.
        fireEvent.mouseDown(document.body);
        await waitFor(() => expect(trigger).toHaveAttribute('aria-expanded', 'false'));

        expect(recordEvent).toHaveBeenCalledTimes(1);

        await openPopover(trigger);

        expect(recordEvent).toHaveBeenCalledTimes(2);
    });

    describe('beside comparison reports', () => {
        const comparisonMatmul = perfRow(11, 'Matmul');
        const comparisonConcat = perfRow(12, 'Concat');
        const thirdReportMatmul = perfRow(21, 'Matmul');
        const thirdReportConcat = perfRow(22, 'Concat');

        it("offers no trigger on a comparison report's rows", () => {
            renderTable([matmul, concat], { comparisonData: [[comparisonMatmul, comparisonConcat]] });

            expect(triggerRows()).toHaveLength(2);
            triggerRows().forEach((row) => expect(row).not.toHaveClass('comparison-row'));
        });

        it("on a comparison report's tab, offers it only on the active report's rows, read from the active report", async () => {
            answerCounters({ [matmul.id!]: MATMUL_COUNTERS });
            renderTable([comparisonMatmul, comparisonConcat], {
                comparisonData: [
                    [matmul, concat],
                    [thirdReportMatmul, thirdReportConcat],
                ],
                activeReportComparisonIndex: 0,
            });

            expect(triggerRows()).toHaveLength(2);
            triggerRows().forEach((row) => expect(row).toHaveClass('comparison-row', 'pattern-0'));

            await openPopover(countersTriggers()[0]);
            await findPanel();

            expect(axiosInstance.get).toHaveBeenCalledExactlyOnceWith(
                `${Endpoints.PERFORMANCE_COUNTERS}/${matmul.id}`,
                {
                    params: { name: ACTIVE_REPORT.reportName },
                },
            );
        });
    });
});
