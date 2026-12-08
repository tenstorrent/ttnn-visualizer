// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { FIGURE_SOURCE_LABELS, FigureSource } from './FigureSources';

export enum PerfChartId {
    OpDurationHistogram = 'perf-chart-op-duration-histogram',
    OpCountVsRuntime = 'perf-chart-op-count-vs-runtime',
    CoreCountKernelRuntime = 'perf-chart-core-count-kernel-runtime',
    KernelDurationVsCoreCount = 'perf-chart-kernel-duration-vs-core-count',
    MatmulCoreCountUtilization = 'perf-chart-matmul-core-count-utilization',
    MatmulDeviceTime = 'perf-chart-matmul-device-time',
    MatmulKernelDurationUtilization = 'perf-chart-matmul-kernel-duration-utilization',
    MatmulUtilizationVsKernelDuration = 'perf-chart-matmul-utilization-vs-kernel-duration',
    ConvCoreCountUtilization = 'perf-chart-conv-core-count-utilization',
    ConvDeviceTime = 'perf-chart-conv-device-time',
    ConvKernelDurationUtilization = 'perf-chart-conv-kernel-duration-utilization',
    ConvUtilizationVsKernelDuration = 'perf-chart-conv-utilization-vs-kernel-duration',
    OperationTypes = 'perf-chart-operation-types',
}

export enum PerfChartGroup {
    ALL = 'all',
    MATMUL = 'matmul',
    CONV = 'conv',
}

/** Shared by the chart-index menu dividers and the on-page section headings so the two can't drift. */
export const PERF_CHART_GROUP_LABELS: Record<PerfChartGroup, string> = {
    [PerfChartGroup.ALL]: 'All operations',
    [PerfChartGroup.MATMUL]: 'Matmul operations',
    [PerfChartGroup.CONV]: 'Conv operations',
};

export const PERF_CHART_TABLE_FILTER_HINT = 'Click an operation to filter the performance table';

export type OnOpCodeClick = (opCode: string) => void;

/**
 * Shared second argument for chart-driven table prefilters. Callers report the gesture and what
 * they drew; the hook decides replace, toggle or clear, because only it can see the selection.
 */
export interface PerfTablePrefilterOptions<T extends string | number = string | number> {
    /** The user held shift: add or remove rather than replacing, and stay on the Charts tab. */
    additive?: boolean;
    /**
     * The values this caller renders a control for. A plain click on the only one of these that is
     * selected clears it. Without the scope the check runs against the whole cross-report filter,
     * which is populated from a wider row set than any single chart draws, so a control that is
     * visibly the sole selection can silently take the replace-and-navigate path instead.
     */
    visibleValues?: readonly T[];
}

/** The ratio `getCoreUtilization` plots, named for the model behind it so it never reads as measured. */
export const MODEL_UTILIZATION_TITLE = 'Performance-Model Utilization';
export const MODEL_UTILIZATION_LABEL = 'Performance-model utilization';

export const PERF_CHART_LABELS: Record<PerfChartId, string> = {
    [PerfChartId.OpDurationHistogram]: 'Op Duration Distribution',
    [PerfChartId.OpCountVsRuntime]: 'Operation Count vs Device Time',
    [PerfChartId.CoreCountKernelRuntime]: 'Core Count + Device Kernel Runtime',
    [PerfChartId.KernelDurationVsCoreCount]: 'Device Kernel Duration vs Core Count',
    [PerfChartId.MatmulCoreCountUtilization]: `Core Count + ${MODEL_UTILIZATION_TITLE}`,
    [PerfChartId.MatmulDeviceTime]: 'Device Time + Ideal Time',
    [PerfChartId.MatmulKernelDurationUtilization]: `Device Kernel Duration + ${MODEL_UTILIZATION_TITLE}`,
    [PerfChartId.MatmulUtilizationVsKernelDuration]: `${MODEL_UTILIZATION_TITLE} vs Device Kernel Duration`,
    [PerfChartId.ConvCoreCountUtilization]: `Core Count + ${MODEL_UTILIZATION_TITLE}`,
    [PerfChartId.ConvDeviceTime]: 'Device Time + Ideal Time',
    [PerfChartId.ConvKernelDurationUtilization]: `Device Kernel Duration + ${MODEL_UTILIZATION_TITLE}`,
    [PerfChartId.ConvUtilizationVsKernelDuration]: `${MODEL_UTILIZATION_TITLE} vs Device Kernel Duration`,
    [PerfChartId.OperationTypes]: 'Operation Types',
};

const DEVICE_PROFILER_TIMING = FIGURE_SOURCE_LABELS[FigureSource.DEVICE_PROFILER];
const OP_METADATA = FIGURE_SOURCE_LABELS[FigureSource.OP_METADATA];
const PERFORMANCE_MODEL = FIGURE_SOURCE_LABELS[FigureSource.PERFORMANCE_MODEL];

const DEVICE_TIME_SOURCE = `Device time from ${DEVICE_PROFILER_TIMING}`;
const KERNEL_DURATION_SOURCE = `Device kernel duration from ${DEVICE_PROFILER_TIMING}`;
const CORE_COUNT_SOURCE = `Core count from ${OP_METADATA}`;
const OP_TYPE_SOURCE = `Op type from ${OP_METADATA}`;
const IDEAL_TIME_SOURCE = `Ideal time from ${PERFORMANCE_MODEL}`;
const MODEL_UTILIZATION_SOURCE = `${MODEL_UTILIZATION_LABEL}: ideal time (${PERFORMANCE_MODEL}) ÷ device kernel duration (${DEVICE_PROFILER_TIMING}) × available cores ÷ used cores`;

const joinSources = (...sources: string[]): string => sources.join(' · ');

/** The line under each chart's title naming the source of every figure it plots. */
export const PERF_CHART_SOURCES: Record<PerfChartId, string> = {
    [PerfChartId.OpDurationHistogram]: joinSources(DEVICE_TIME_SOURCE, OP_TYPE_SOURCE),
    [PerfChartId.OpCountVsRuntime]: joinSources(OP_TYPE_SOURCE, DEVICE_TIME_SOURCE),
    [PerfChartId.CoreCountKernelRuntime]: joinSources(CORE_COUNT_SOURCE, KERNEL_DURATION_SOURCE),
    [PerfChartId.KernelDurationVsCoreCount]: joinSources(KERNEL_DURATION_SOURCE, CORE_COUNT_SOURCE),
    [PerfChartId.MatmulCoreCountUtilization]: joinSources(CORE_COUNT_SOURCE, MODEL_UTILIZATION_SOURCE),
    [PerfChartId.MatmulDeviceTime]: joinSources(DEVICE_TIME_SOURCE, IDEAL_TIME_SOURCE),
    [PerfChartId.MatmulKernelDurationUtilization]: MODEL_UTILIZATION_SOURCE,
    [PerfChartId.MatmulUtilizationVsKernelDuration]: MODEL_UTILIZATION_SOURCE,
    [PerfChartId.ConvCoreCountUtilization]: joinSources(CORE_COUNT_SOURCE, MODEL_UTILIZATION_SOURCE),
    [PerfChartId.ConvDeviceTime]: joinSources(DEVICE_TIME_SOURCE, IDEAL_TIME_SOURCE),
    [PerfChartId.ConvKernelDurationUtilization]: MODEL_UTILIZATION_SOURCE,
    [PerfChartId.ConvUtilizationVsKernelDuration]: MODEL_UTILIZATION_SOURCE,
    [PerfChartId.OperationTypes]: OP_TYPE_SOURCE,
};

export interface PerfChartIndexEntry {
    id: string;
    label: string;
    group: PerfChartGroup;
}

export const FILTERABLE_CHART_ENTRIES: PerfChartIndexEntry[] = [
    {
        id: PerfChartId.OpDurationHistogram,
        label: PERF_CHART_LABELS[PerfChartId.OpDurationHistogram],
        group: PerfChartGroup.ALL,
    },
    {
        id: PerfChartId.OpCountVsRuntime,
        label: PERF_CHART_LABELS[PerfChartId.OpCountVsRuntime],
        group: PerfChartGroup.ALL,
    },
    {
        id: PerfChartId.CoreCountKernelRuntime,
        label: PERF_CHART_LABELS[PerfChartId.CoreCountKernelRuntime],
        group: PerfChartGroup.ALL,
    },
    {
        id: PerfChartId.KernelDurationVsCoreCount,
        label: PERF_CHART_LABELS[PerfChartId.KernelDurationVsCoreCount],
        group: PerfChartGroup.ALL,
    },
];

export const MATMUL_CHART_ENTRIES: PerfChartIndexEntry[] = [
    {
        id: PerfChartId.MatmulCoreCountUtilization,
        label: PERF_CHART_LABELS[PerfChartId.MatmulCoreCountUtilization],
        group: PerfChartGroup.MATMUL,
    },
    {
        id: PerfChartId.MatmulDeviceTime,
        label: PERF_CHART_LABELS[PerfChartId.MatmulDeviceTime],
        group: PerfChartGroup.MATMUL,
    },
    {
        id: PerfChartId.MatmulKernelDurationUtilization,
        label: PERF_CHART_LABELS[PerfChartId.MatmulKernelDurationUtilization],
        group: PerfChartGroup.MATMUL,
    },
    {
        id: PerfChartId.MatmulUtilizationVsKernelDuration,
        label: PERF_CHART_LABELS[PerfChartId.MatmulUtilizationVsKernelDuration],
        group: PerfChartGroup.MATMUL,
    },
];

export const CONV_CHART_ENTRIES: PerfChartIndexEntry[] = [
    {
        id: PerfChartId.ConvCoreCountUtilization,
        label: PERF_CHART_LABELS[PerfChartId.ConvCoreCountUtilization],
        group: PerfChartGroup.CONV,
    },
    {
        id: PerfChartId.ConvDeviceTime,
        label: PERF_CHART_LABELS[PerfChartId.ConvDeviceTime],
        group: PerfChartGroup.CONV,
    },
    {
        id: PerfChartId.ConvKernelDurationUtilization,
        label: PERF_CHART_LABELS[PerfChartId.ConvKernelDurationUtilization],
        group: PerfChartGroup.CONV,
    },
    {
        id: PerfChartId.ConvUtilizationVsKernelDuration,
        label: PERF_CHART_LABELS[PerfChartId.ConvUtilizationVsKernelDuration],
        group: PerfChartGroup.CONV,
    },
];

/**
 * Most bars an operation-indexed bar chart draws, across all its reports, before consecutive
 * operations share a bar. Plotly lays out one SVG path per bar and its cost grows faster than the
 * count: 2,000 bars plot in tens of milliseconds, 20,000 in about a second and 100,000 in over
 * twenty. Two thousand is still about one bar per pixel across a full-width chart. A comparison
 * shares the budget, so two 1,500-operation reports already draw two operations per bar.
 */
export const PERF_CHART_MAX_BAR_COLUMNS = 2000;

/**
 * Points above which a markers-only scatter draws through WebGL. An SVG scatter adds one DOM
 * node per point; below this the SVG version is cheap and keeps its exact look.
 */
export const PERF_CHART_WEBGL_POINT_THRESHOLD = 5000;

/**
 * Which value a bar keeps when it covers a run of operations: the one a reader scans the chart for.
 * Device time keeps the highest, so one slow operation stands out; core count keeps the lowest, so an
 * operation that ran on few cores does, beside the runtime or utilisation drawn over it.
 */
export enum OperationBinSummary {
    HIGHEST = 'highest',
    LOWEST = 'lowest',
}

/**
 * Which value a line beside the bars keeps once a point covers a run of operations. Always the highest,
 * whatever its bars keep, so one outlying operation still shows on the line.
 */
export const PERF_CHART_LINE_BIN_SUMMARY = OperationBinSummary.HIGHEST;

const NO_OPERATION_BAR_HINTS: string[] = [];

/**
 * Says so when a chart's bars, and the line drawn over them, each summarise a run of operations rather
 * than one. The line keeps `PERF_CHART_LINE_BIN_SUMMARY`, which can differ from the bars' summary.
 */
export const getOperationBarHints = (operationsPerBar: number, summary: OperationBinSummary): string[] =>
    operationsPerBar > 1
        ? [
              `Each bar shows the ${summary} value of up to ${operationsPerBar.toLocaleString()} consecutive operations`,
              `The line shows the ${PERF_CHART_LINE_BIN_SUMMARY} value of each bar's operations`,
          ]
        : NO_OPERATION_BAR_HINTS;
