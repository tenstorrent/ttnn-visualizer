// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useCallback, useMemo } from 'react';
import type { Annotations, Layout, PlotData, PlotMouseEvent, Shape } from 'plotly.js';
import Plot from '../../libs/PlotComponent';
import PerfChartHint from '../performance/PerfChartHint';
import {
    ALLOCATION_KIND_LABEL,
    ALLOCATION_SIZE_FILTER_HINT,
    ALLOCATION_SIZE_HISTOGRAM_HEIGHT,
    SIZE_BASIS_BY_ALLOCATION_KIND,
    SMALL_ALLOCATION_BAND_OPACITY,
    SMALL_ALLOCATION_THRESHOLD_BYTES,
    UNSELECTED_BUCKET_OPACITY,
    getAllocationKindColours,
} from '../../definitions/AllocationSizes';
import {
    PerfChartConfig,
    getPerfChartAxisChrome,
    getPerfChartChrome,
    getPerfChartHoverLabel,
} from '../../definitions/PlotConfigurations';
import { TEST_IDS } from '../../definitions/TestIds';
import { getAllocationSampleLabel, isSmallAllocationBucket } from '../../functions/allocationSizes';
import { formatMemorySize } from '../../functions/math';
import { escapePlotlyText, formatPowerOfTwoBytes, formatPowerOfTwoBytesRange } from '../../functions/formatting';
import { AllocationSizeHistogramData } from '../../model/AllocationSizes';

type BucketCustomData = [range: string, bucketTotal: number, samples: string];

// Without a size of its own, Plotly's container collapses to nothing when a selection redraws the chart.
const PLOT_STYLE = { width: '100%', height: ALLOCATION_SIZE_HISTOGRAM_HEIGHT };

interface AllocationSizeHistogramProps {
    histogram: AllocationSizeHistogramData;
    selectedExponent: number | null;
    onSelectBucket: (exponent: number | null) => void;
    operationLabelById: ReadonlyMap<number, string>;
}

function AllocationSizeHistogram({
    histogram,
    selectedExponent,
    onSelectBucket,
    operationLabelById,
}: AllocationSizeHistogramProps) {
    // Resolved on use, not at import: these read from the stylesheet.
    const { chrome, colours } = useMemo(
        () => ({ chrome: getPerfChartChrome(), colours: getAllocationKindColours() }),
        [],
    );
    const { buckets, kinds } = histogram;

    const chartData = useMemo<Partial<PlotData>[]>(() => {
        const labels = buckets.map((bucket) => formatPowerOfTwoBytes(bucket.exponent));
        const opacity =
            selectedExponent === null
                ? 1
                : buckets.map((bucket) => (bucket.exponent === selectedExponent ? 1 : UNSELECTED_BUCKET_OPACITY));

        return kinds.map((kind) => {
            const label = ALLOCATION_KIND_LABEL[kind];
            const customdata: BucketCustomData[] = buckets.map((bucket) => [
                formatPowerOfTwoBytesRange(bucket.exponent),
                bucket.allocations.length,
                bucket.samplesByKind[kind]
                    .map((allocation) => escapePlotlyText(getAllocationSampleLabel(allocation, operationLabelById)))
                    .join('<br>'),
            ]);

            return {
                x: labels,
                // Null rather than zero, so an absent kind adds no zero-height hover target.
                y: buckets.map((bucket) => bucket.countByKind[kind] || null),
                type: 'bar',
                name: label,
                marker: { color: colours[kind], opacity, line: { color: chrome.line, width: 1 } },
                customdata: customdata as unknown as PlotData['customdata'],
                hovertemplate: `<b>%{customdata[0]}</b> ${SIZE_BASIS_BY_ALLOCATION_KIND[kind]}<br>${label}: %{y:,} of %{customdata[1]:,}<br>%{customdata[2]}<extra></extra>`,
            };
        });
    }, [buckets, kinds, selectedExponent, colours, chrome.line, operationLabelById]);

    const layout = useMemo<Partial<Layout>>(() => {
        // Buckets ascend, so the small ones are a prefix.
        const lastSmallIndex = buckets.filter(isSmallAllocationBucket).length - 1;
        // Paper fractions survive redraws; a category axis autoranges to [-0.5, N - 0.5], so column i spans [i, i + 1] / N.
        const smallBandEnd = (lastSmallIndex + 1) / buckets.length;
        const shapes: Partial<Shape>[] =
            lastSmallIndex === -1
                ? []
                : [
                      {
                          type: 'rect',
                          xref: 'paper',
                          yref: 'paper',
                          x0: 0,
                          x1: smallBandEnd,
                          y0: 0,
                          y1: 1,
                          fillcolor: chrome.line,
                          opacity: SMALL_ALLOCATION_BAND_OPACITY,
                          line: { width: 0 },
                          layer: 'below',
                      },
                  ];
        const annotations: Partial<Annotations>[] =
            lastSmallIndex === -1
                ? []
                : [
                      {
                          xref: 'paper',
                          yref: 'paper',
                          x: smallBandEnd / 2,
                          y: 1,
                          xanchor: 'center',
                          yanchor: 'bottom',
                          text: `Under ${formatMemorySize(SMALL_ALLOCATION_THRESHOLD_BYTES)}`,
                          showarrow: false,
                          font: { color: chrome.text, size: 11 },
                      },
                  ];

        return {
            autosize: true,
            height: ALLOCATION_SIZE_HISTOGRAM_HEIGHT,
            margin: { l: 60, r: 20, t: 30, b: 60 },
            paper_bgcolor: 'transparent',
            plot_bgcolor: 'transparent',
            font: { color: chrome.text },
            barmode: 'stack',
            bargap: 0.15,
            dragmode: false,
            xaxis: {
                ...getPerfChartAxisChrome(chrome),
                title: { text: 'Size (each column runs to double its label)' },
                type: 'category',
                showgrid: false,
            },
            yaxis: {
                ...getPerfChartAxisChrome(chrome),
                title: { text: 'Allocations' },
                rangemode: 'tozero',
            },
            hoverlabel: getPerfChartHoverLabel(chrome),
            hovermode: 'closest',
            legend: { orientation: 'h', x: 1, xanchor: 'right', y: 1, yanchor: 'bottom' },
            shapes,
            annotations,
        };
    }, [buckets, chrome]);

    const handleClick = useCallback(
        (event: Readonly<PlotMouseEvent>) => {
            const bucket = buckets[event.points[0]?.pointIndex ?? -1];

            if (bucket === undefined || bucket.allocations.length === 0) {
                return;
            }

            onSelectBucket(bucket.exponent === selectedExponent ? null : bucket.exponent);
        },
        [buckets, onSelectBucket, selectedExponent],
    );

    return (
        <div
            className='allocation-size-histogram'
            data-testid={TEST_IDS.ALLOCATION_SIZE_HISTOGRAM}
        >
            <PerfChartHint text={ALLOCATION_SIZE_FILTER_HINT} />
            <Plot
                className='chart'
                data={chartData}
                layout={layout}
                config={PerfChartConfig}
                onClick={handleClick}
                useResizeHandler
                style={PLOT_STYLE}
            />
        </div>
    );
}

export default AllocationSizeHistogram;
