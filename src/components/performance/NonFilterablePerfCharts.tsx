// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { useAtomValue } from 'jotai';
import PerfCoreCountUtilizationChart from './PerfCoreCountUtilizationChart';
import { Marker } from '../../definitions/PerfTable';
import { TypedPerfTableRow } from '../../model/PerfTable';
import PerfOperationTypesChart from './PerfOperationTypesChart';
import SkeletalChart from './SkeletalChart';
import PerfOperationKernelUtilizationChart from './PerfOperationKernelUtilizationChart';
import PerfKernelDurationUtilizationChart from './PerfKernelDurationUtilizationChart';
import { activePerformanceReportAtom, comparisonPerformanceReportListAtom } from '../../store/app';
import PerfDeviceTimeChart from './PerfDeviceTimeChart';
import { resolveMaxCores } from '../../functions/getCoreCount';
import { usePerfMeta } from '../../hooks/useAPI';
import {
    OnOpCodeClick,
    PERF_CHART_GROUP_LABELS,
    PerfChartGroup,
    PerfChartId,
} from '../../definitions/PerformanceCharts';
import { getOperationTypesChartId } from '../../functions/buildChartIndexEntries';

const NO_SECONDARY_DATA: TypedPerfTableRow[][] = [];

interface NonFilterablePerfChartsProps {
    chartData: TypedPerfTableRow[];
    secondaryData?: TypedPerfTableRow[][];
    opCodeOptions: Marker[];
    matmulData: TypedPerfTableRow[][];
    convData: TypedPerfTableRow[][];
    hasMatmulData: boolean;
    hasConvData: boolean;
    onOpCodeClick?: OnOpCodeClick;
}

const NonFilterablePerfCharts = ({
    chartData,
    secondaryData = NO_SECONDARY_DATA,
    opCodeOptions,
    matmulData,
    convData,
    hasMatmulData,
    hasConvData,
    onOpCodeClick,
}: NonFilterablePerfChartsProps) => {
    const performanceReport = useAtomValue(activePerformanceReportAtom);
    const comparisonReportList = useAtomValue(comparisonPerformanceReportListAtom);

    const { data: deviceMeta } = usePerfMeta();

    const datasets = [chartData, ...(secondaryData || [])].filter((set) => set.length > 0);
    const maxCores = resolveMaxCores(deviceMeta, datasets[0] ?? []);

    return (
        <>
            {/* Continues the "All operations" section opened by PerfCharts, so it carries no heading of its own. */}
            <div className='operation-types-charts'>
                {performanceReport && (
                    <PerfOperationTypesChart
                        className='flex-chart'
                        reportTitle={comparisonReportList ? performanceReport.reportName : ''}
                        data={chartData}
                        opCodes={opCodeOptions}
                        id={getOperationTypesChartId('active')}
                        onOpCodeClick={onOpCodeClick}
                    />
                )}

                {comparisonReportList?.map((report, index) => (
                    <PerfOperationTypesChart
                        key={`${report}-${index}`}
                        className='flex-chart'
                        reportTitle={performanceReport ? report : ''}
                        data={secondaryData[index]}
                        opCodes={opCodeOptions}
                        id={getOperationTypesChartId(`comparison-${index}`)}
                        onOpCodeClick={onOpCodeClick}
                    />
                ))}
            </div>

            <h2>{PERF_CHART_GROUP_LABELS[PerfChartGroup.MATMUL]}</h2>

            {hasMatmulData ? (
                <>
                    <PerfCoreCountUtilizationChart
                        datasets={matmulData}
                        maxCores={maxCores}
                        chartId={PerfChartId.MatmulCoreCountUtilization}
                    />

                    <PerfDeviceTimeChart
                        datasets={matmulData}
                        chartId={PerfChartId.MatmulDeviceTime}
                    />

                    <PerfOperationKernelUtilizationChart
                        datasets={matmulData}
                        maxCores={maxCores}
                        chartId={PerfChartId.MatmulKernelDurationUtilization}
                    />

                    <PerfKernelDurationUtilizationChart
                        datasets={matmulData}
                        maxCores={maxCores}
                        chartId={PerfChartId.MatmulUtilizationVsKernelDuration}
                    />
                </>
            ) : (
                <SkeletalChart />
            )}

            <h2>{PERF_CHART_GROUP_LABELS[PerfChartGroup.CONV]}</h2>

            {hasConvData ? (
                <>
                    <PerfCoreCountUtilizationChart
                        datasets={convData}
                        maxCores={maxCores}
                        chartId={PerfChartId.ConvCoreCountUtilization}
                    />

                    <PerfDeviceTimeChart
                        datasets={convData}
                        chartId={PerfChartId.ConvDeviceTime}
                    />

                    <PerfOperationKernelUtilizationChart
                        datasets={convData}
                        maxCores={maxCores}
                        chartId={PerfChartId.ConvKernelDurationUtilization}
                    />

                    <PerfKernelDurationUtilizationChart
                        datasets={convData}
                        maxCores={maxCores}
                        chartId={PerfChartId.ConvUtilizationVsKernelDuration}
                    />
                </>
            ) : (
                <SkeletalChart />
            )}
        </>
    );
};

export default NonFilterablePerfCharts;
