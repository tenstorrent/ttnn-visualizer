// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { KeyboardEvent, MouseEvent, useCallback, useId, useMemo, useRef } from 'react';
import { Button, ButtonGroup, ButtonVariant, Size } from '@blueprintjs/core';
import { useAtomValue } from 'jotai';
import { Annotations, ClickAnnotationEvent, PlotData } from 'plotly.js';
import { Marker } from '../../definitions/PerfTable';
import { TypedPerfTableRow } from '../../model/PerfTable';
import {
    DurationHistogramBucketSegment,
    EMPTY_SAMPLES_SUMMARY,
    OTHER_OP_CODE_COLOUR,
    OTHER_OP_CODE_LABEL,
    PERF_DURATION_BUCKET_ANNOTATION_FONT_SIZE,
    PERF_DURATION_BUCKET_ANNOTATION_Y_SHIFT,
    PERF_DURATION_BUCKET_AXIS_TITLE_STANDOFF,
    PERF_DURATION_BUCKET_FILTER_HINT,
    PERF_DURATION_BUCKET_GROUP_LABEL,
    PERF_DURATION_HISTOGRAM_ACTIVE_REPORT_SUBTITLE,
    PERF_DURATION_HISTOGRAM_EMPTY_MESSAGE,
    SAMPLE_OPS_PER_BUCKET,
} from '../../definitions/PerfDurationHistogram';
import { OnOpCodeClick, PERF_CHART_LABELS, PerfChartId } from '../../definitions/PerformanceCharts';
import {
    PERF_CHART_TRANSPARENT,
    PerfChartChrome,
    PlotConfiguration,
    getPerfChartChrome,
} from '../../definitions/PlotConfigurations';
import { TEST_IDS } from '../../definitions/TestIds';
import buildDurationHistogram from '../../functions/buildDurationHistogram';
import { getHistogramOpCodeStacks } from '../../functions/getDisplayedHistogramOpCodes';
import { useHandlePerfChartPlotClick } from '../../hooks/useHandlePerfChartPlotClick';
import { usePrefilterPerfTableByDurationBucket } from '../../hooks/usePrefilterPerfTableByDurationBucket';
import { durationBucketFilterListAtom } from '../../store/app';
import PerfChart from './PerfChart';
import PerfChartFrame from './PerfChartFrame';
import { PerfChartHintItem } from './PerfChartHint';
import PerfChartOpCodePicker from './PerfChartOpCodePicker';
import 'styles/components/PerfDurationHistogram.scss';

/** Plotly hovertemplate indexes: [0]=rawOpCode, [1]=bucketTotal, [2]=sampleOpsSummary */
type DurationHistogramCustomData = [string, number, string];

interface OtherBucketStats {
    count: number;
    sampleOpsSummary: string;
}

/** The axis line colour doubles as the muted tone, matching how Blueprint dims a disabled control. */
const getBucketLabelColour = (chrome: PerfChartChrome, isSelected: boolean, isEmpty: boolean): string => {
    if (isSelected) {
        return chrome.surface;
    }

    return isEmpty ? chrome.line : chrome.text;
};

interface PerfDurationHistogramProps {
    rows: TypedPerfTableRow[];
    selectedOpCodes: Marker[];
    onOpCodeClick?: OnOpCodeClick;
    /** When true, surface that comparison reports are not plotted here. */
    hasComparisonReports?: boolean;
}

function PerfDurationHistogram({
    rows,
    selectedOpCodes,
    onOpCodeClick,
    hasComparisonReports = false,
}: PerfDurationHistogramProps) {
    const histogramData = useMemo(() => buildDurationHistogram(rows), [rows]);
    const handlePlotClick = useHandlePerfChartPlotClick(onOpCodeClick);
    const selectedBucketMinUsList = useAtomValue(durationBucketFilterListAtom);
    const prefilterPerfTableByDurationBucket = usePrefilterPerfTableByDurationBucket();

    const bucketList = useMemo(() => histogramData.buckets.map((entry) => entry.bucket), [histogramData.buckets]);

    const bucketLabels = useMemo(() => bucketList.map((bucket) => bucket.label), [bucketList]);

    const bucketMinUsList = useMemo(() => bucketList.map((bucket) => bucket.minUs), [bucketList]);

    // One control per column, standing in for the x tick labels. Selection inverts the control:
    // the text colour becomes the fill and the label flips to the page surface to stay legible,
    // so returning from the table shows which column the filter came from. Decades run contiguously
    // between the extremes, so an empty column can sit between populated ones; its control is muted
    // and stops capturing clicks because there is no column here to filter by.
    //
    // These annotations are the pointer surface only: they take no focus and carry no name, so the
    // button row below the plot repeats each range as a real toggle for keyboard and assistive
    // technology.
    //
    // Emptiness is judged against the plotted rows — the active report — so a decade populated only
    // in a comparison report is inert here while the table's own bucket filter still offers it.
    // That matches the subtitle: the chart is an active-report view onto a cross-report filter.
    const bucketAnnotations = useMemo<Partial<Annotations>[]>(() => {
        const chrome = getPerfChartChrome();
        const bucketCount = histogramData.buckets.length;

        return histogramData.buckets.map(({ bucket, totalCount }, index) => {
            const isEmpty = totalCount === 0;
            const isSelected = selectedBucketMinUsList.includes(bucket.minUs);

            return {
                // Pin each control to its column by paper fraction, not an axis-referenced x.
                // Selecting a control flips its fill, so react-plotly redraws that single annotation in
                // place; Plotly's incremental redraw resolves an axis-referenced x against a stale
                // category range, and the selected control jumps sideways (#1868). A paper x sidesteps
                // the axis: the columns are evenly spaced, so (index + 0.5) / bucketCount lands on the
                // same centre as the bar, and it holds through the redraw. 'center' keeps the box on
                // that centre — paper's default 'auto' anchor would pull the edge columns inward.
                //
                // The fraction is exact only because Plotly autoranges this category axis to
                // [-0.5, N-0.5], which puts category i at (i + 0.5) / N of the plot area. Pinning an
                // explicit xaxis.range, switching to a numeric x, or adding a non-bar overlay trace
                // breaks that mapping and detaches every control from its column.
                x: (index + 0.5) / bucketCount,
                xref: 'paper',
                xanchor: 'center',
                y: 0,
                yref: 'paper',
                yanchor: 'top',
                yshift: PERF_DURATION_BUCKET_ANNOTATION_Y_SHIFT,
                text: bucket.label,
                showarrow: false,
                captureevents: !isEmpty,
                borderwidth: 1,
                borderpad: 4,
                bgcolor: isSelected ? chrome.text : PERF_CHART_TRANSPARENT,
                bordercolor: isSelected ? chrome.text : chrome.line,
                font: {
                    size: PERF_DURATION_BUCKET_ANNOTATION_FONT_SIZE,
                    color: getBucketLabelColour(chrome, isSelected, isEmpty),
                },
            };
        });
    }, [histogramData.buckets, selectedBucketMinUsList]);

    // Shared by the annotations and the button row, so the pointer and keyboard paths cannot drift.
    const selectBucketAt = useCallback(
        (index: number, additive: boolean) => {
            const entry = histogramData.buckets[index];

            if (!entry || entry.totalCount === 0) {
                return;
            }

            // The bucket list scopes click-again-to-clear to the controls actually drawn here: the
            // filter is cross-report, so it can hold decades this active-report chart never draws.
            prefilterPerfTableByDurationBucket(entry.bucket.minUs, {
                additive,
                visibleValues: bucketMinUsList,
            });
        },
        [bucketMinUsList, histogramData.buckets, prefilterPerfTableByDurationBucket],
    );

    const handleAnnotationClick = useCallback(
        (event: Readonly<ClickAnnotationEvent>) => selectBucketAt(event.index, Boolean(event.event?.shiftKey)),
        [selectBucketAt],
    );

    const colourByOpCode = useMemo(
        () => new Map<string, Marker['colour']>(selectedOpCodes.map((marker) => [marker.opCode, marker.colour])),
        [selectedOpCodes],
    );

    const { displayedOpCodes, rolledUpOpCodes } = useMemo(
        () => getHistogramOpCodeStacks(histogramData),
        [histogramData],
    );

    const segmentMaps = useMemo(
        () =>
            histogramData.buckets.map(
                (bucket) =>
                    new Map<string, DurationHistogramBucketSegment>(
                        bucket.segmentsByOpCode.map((segment) => [segment.rawOpCode, segment]),
                    ),
            ),
        [histogramData.buckets],
    );

    const otherBucketStats = useMemo((): OtherBucketStats[] => {
        if (rolledUpOpCodes.size === 0) {
            return [];
        }

        return segmentMaps.map((segmentMap) => {
            let count = 0;
            const samples: string[] = [];

            rolledUpOpCodes.forEach((opCode) => {
                const segment = segmentMap.get(opCode);
                if (!segment) {
                    return;
                }

                count += segment.count;
                samples.push(...segment.sampleOps);
            });

            return {
                count,
                sampleOpsSummary: samples.slice(0, SAMPLE_OPS_PER_BUCKET).join(', ') || EMPTY_SAMPLES_SUMMARY,
            };
        });
    }, [rolledUpOpCodes, segmentMaps]);

    const chartData = useMemo(() => {
        return displayedOpCodes.map((rawOpCode) => {
            const isOther = rawOpCode === OTHER_OP_CODE_LABEL;

            const customData: DurationHistogramCustomData[] = histogramData.buckets.map((bucket, bucketIndex) => {
                if (isOther) {
                    return [
                        '',
                        bucket.totalCount,
                        otherBucketStats[bucketIndex]?.sampleOpsSummary ?? EMPTY_SAMPLES_SUMMARY,
                    ];
                }

                const segment = segmentMaps[bucketIndex].get(rawOpCode);
                const sampleOpsSummary = (segment?.sampleOps ?? []).join(', ') || EMPTY_SAMPLES_SUMMARY;

                return [rawOpCode, bucket.totalCount, sampleOpsSummary];
            });

            return {
                x: bucketLabels,
                y: histogramData.buckets.map((_, bucketIndex) => {
                    if (isOther) {
                        return otherBucketStats[bucketIndex]?.count ?? 0;
                    }

                    return segmentMaps[bucketIndex].get(rawOpCode)?.count ?? 0;
                }),
                type: 'bar',
                name: rawOpCode,
                customdata: customData as unknown as PlotData['customdata'],
                hovertemplate: '%{x}<br />%{fullData.name}: %{y}<br />Bucket total: %{customdata[1]}<extra></extra>',
                marker: {
                    color: isOther ? OTHER_OP_CODE_COLOUR : colourByOpCode.get(rawOpCode),
                },
            } as Partial<PlotData>;
        });
    }, [bucketLabels, colourByOpCode, displayedOpCodes, histogramData.buckets, otherBucketStats, segmentMaps]);

    // Memoized because PerfChart derives the Plotly layout from it, and Plotly diffs layout
    // by reference — a fresh object here redraws the chart on every PerfReport render.
    const configuration = useMemo<PlotConfiguration>(
        () => ({
            margin: {
                l: 50,
                r: 0,
                b: 80,
                t: 0,
            },
            barMode: 'stack',
            showLegend: false,
            annotations: bucketAnnotations,
            xAxis: {
                title: {
                    text: 'Device time',
                    standoff: PERF_DURATION_BUCKET_AXIS_TITLE_STANDOFF,
                },
                // The bucket annotations carry the range labels, so ticks would duplicate them
                showticklabels: false,
            },
            yAxis: {
                title: {
                    text: 'Op count',
                },
            },
        }),
        [bucketAnnotations],
    );

    // "Other" rejects plot clicks, and so do the op codes rolled up into it, so the picker leaves them out too.
    const pickerOpCodes = useMemo(
        () => displayedOpCodes.filter((opCode) => opCode !== OTHER_OP_CODE_LABEL),
        [displayedOpCodes],
    );

    // Blueprint's Button cancels the native Enter/Space activation and calls element.click() on
    // keyup instead (useInteractiveAttributes), and that click carries no modifiers. So a shifted
    // key records which button it was pressed on, and only a keyboard click on that same button
    // consumes it: being programmatic, that click reports detail 0 where a pointer click reports at
    // least 1. The Enter or Space keyup (which Blueprint handles after its click) and blur disarm it,
    // so a shifted key whose click never comes cannot make a later activation additive. Shift's own
    // keyup leaves it armed, as Shift may be released before the activation key.
    const shiftKeyButtonIndexRef = useRef<number | null>(null);

    const disarmShiftKey = useCallback(() => {
        shiftKeyButtonIndexRef.current = null;
    }, []);

    const handleBucketKeyUp = useCallback((event: KeyboardEvent<HTMLElement>) => {
        if (event.key === 'Enter' || event.key === ' ') {
            shiftKeyButtonIndexRef.current = null;
        }
    }, []);

    const handleBucketKeyDown = useCallback((index: number, event: KeyboardEvent<HTMLElement>) => {
        if (event.key === 'Enter' || event.key === ' ') {
            shiftKeyButtonIndexRef.current = event.shiftKey ? index : null;
        }
    }, []);

    const handleBucketClick = useCallback(
        (index: number, event: MouseEvent<HTMLElement>) => {
            const isKeyboardClick = event.detail === 0;
            const additive = event.shiftKey || (isKeyboardClick && shiftKeyButtonIndexRef.current === index);

            shiftKeyButtonIndexRef.current = null;
            selectBucketAt(index, additive);
        },
        [selectBucketAt],
    );

    // The bucket group points at the hint, so a screen reader announces the additive keys on entering it
    const hintId = useId();
    const chartHints = useMemo<PerfChartHintItem[]>(
        () => [{ text: PERF_DURATION_BUCKET_FILTER_HINT, id: hintId }],
        [hintId],
    );

    const controls = useMemo(
        () => (
            <>
                <ButtonGroup
                    role='group'
                    aria-label={PERF_DURATION_BUCKET_GROUP_LABEL}
                    aria-describedby={hintId}
                    variant={ButtonVariant.OUTLINED}
                    size={Size.SMALL}
                >
                    {histogramData.buckets.map(({ bucket, totalCount }, index) => {
                        const isSelected = selectedBucketMinUsList.includes(bucket.minUs);

                        return (
                            <Button
                                key={bucket.minUs}
                                text={bucket.label}
                                active={isSelected}
                                aria-pressed={isSelected}
                                disabled={totalCount === 0}
                                onClick={(event) => handleBucketClick(index, event)}
                                onKeyDown={(event) => handleBucketKeyDown(index, event)}
                                onKeyUp={handleBucketKeyUp}
                                onBlur={disarmShiftKey}
                            />
                        );
                    })}
                </ButtonGroup>

                {onOpCodeClick && (
                    <PerfChartOpCodePicker
                        opCodes={pickerOpCodes}
                        onOpCodeClick={onOpCodeClick}
                        chartName={PERF_CHART_LABELS[PerfChartId.OpDurationHistogram]}
                    />
                )}
            </>
        ),
        [
            disarmShiftKey,
            handleBucketClick,
            handleBucketKeyDown,
            handleBucketKeyUp,
            hintId,
            histogramData.buckets,
            onOpCodeClick,
            pickerOpCodes,
            selectedBucketMinUsList,
        ],
    );

    const subtitle = hasComparisonReports ? PERF_DURATION_HISTOGRAM_ACTIVE_REPORT_SUBTITLE : undefined;

    return (
        <div
            className='perf-duration-histogram-chart'
            data-testid={TEST_IDS.PERF_DURATION_HISTOGRAM}
        >
            {histogramData.buckets.length === 0 ? (
                <PerfChartFrame
                    chartId={PerfChartId.OpDurationHistogram}
                    subtitle={subtitle}
                    isClickable={false}
                >
                    <p className='perf-duration-histogram-empty'>{PERF_DURATION_HISTOGRAM_EMPTY_MESSAGE}</p>
                </PerfChartFrame>
            ) : (
                <div className='perf-duration-histogram'>
                    <PerfChart
                        chartId={PerfChartId.OpDurationHistogram}
                        subtitle={subtitle}
                        chartData={chartData}
                        configuration={configuration}
                        onPlotClick={onOpCodeClick ? handlePlotClick : undefined}
                        onAnnotationClick={handleAnnotationClick}
                        hints={chartHints}
                        controls={controls}
                    />
                </div>
            )}
        </div>
    );
}

export default PerfDurationHistogram;
