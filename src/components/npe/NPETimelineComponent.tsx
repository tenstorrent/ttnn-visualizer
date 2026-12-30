// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import React, { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { PopoverPosition, Tooltip } from '@blueprintjs/core';
import { useAtomValue } from 'jotai';
import { calculateLinkCongestionColor } from './drawingApi';
import {
    NPERootZoneUXInfo,
    NPEZone,
    NPE_LINK,
    NoCType,
    TimestepData,
    UNKNOWN_LINK_DEMAND,
    ZoneDrawingInfo,
    getKernelColor,
} from '../../model/NPEModel';
import { altCongestionColorsAtom } from '../../store/app';
import getWorstLinkDemand from '../../functions/getWorstLinkDemand';
import reduceToColumns from '../../functions/reduceToColumns';
import { formatPercentage } from '../../functions/math';
import { TIMELINE_FIGURES_NOTE } from '../../definitions/NPEData';

interface Rect {
    x: number;
    y: number;
    width: number;
    height: number;
}

interface NPEHeatMapProps {
    timestepList: TimestepData[];
    canvasWidth: number;
    useTimesteps: boolean;
    currentTimestep?: number;
    cyclesPerTimestep: number;
    selectedZoneList: NPERootZoneUXInfo[];
    nocType?: NoCType | null;
    navigationCallback: (timestepIndex: number) => void;
}
export const HEATMAP_HEIGHT = 30;
const ZONE_HEIGHT = 10;

const NPETimelineComponent = ({
    timestepList,
    canvasWidth,
    nocType = null,
    useTimesteps,
    currentTimestep,
    cyclesPerTimestep,
    selectedZoneList = [],
    navigationCallback,
}: NPEHeatMapProps) => {
    const altCongestionColors = useAtomValue(altCongestionColorsAtom);
    // The heatmap canvas repaints only when its pixels change (data / width /
    // zones). The playhead — the only thing a scrub moves — is a positioned div
    // above it, so a tick costs one style update rather than any canvas work. #1803.
    const heatmapCanvasRef = useRef<HTMLCanvasElement | null>(null);
    const stackRef = useRef<HTMLDivElement | null>(null);
    const [hoverMap, setHoverMap] = useState<Map<string, Rect>>(new Map());

    const getZoneDrawingModel = useCallback(
        (zones: NPEZone[], depth: number): ZoneDrawingInfo[] => {
            return zones.flatMap((zone) => {
                return [
                    {
                        id: zone.id,
                        depth,
                        start: zone.start / cyclesPerTimestep,
                        end: zone.end / cyclesPerTimestep,
                    } as ZoneDrawingInfo,
                    // TODO: @aidemsined to look at this
                    // eslint-disable-next-line react-hooks/immutability
                    ...getZoneDrawingModel(zone.zones, depth + 1),
                ];
            });
        },
        [cyclesPerTimestep],
    );

    const zoneRanges = useMemo(() => {
        let maxZoneDepth = 0;
        let groupIndex = -1;
        return {
            range: selectedZoneList.flatMap((rootZone) => {
                // eslint-disable-next-line react-hooks/immutability
                groupIndex += 1;
                const childZones = rootZone.expandedState ? getZoneDrawingModel(rootZone.zones, 1) : [];
                const maxDepth = childZones.length ? Math.max(...childZones.map((z) => z.depth)) : 0;
                maxZoneDepth += 1 + maxDepth;
                return rootZone.zones.map((zone) => ({
                    groupIndex,
                    maxDepth,
                    proc: rootZone.proc,
                    start: zone.start / cyclesPerTimestep,
                    end: zone.end / cyclesPerTimestep,
                    zones: childZones,
                }));
            }),
            maxZoneDepth,
        };
    }, [selectedZoneList, cyclesPerTimestep, getZoneDrawingModel]);

    const canvasZoneHeight = zoneRanges.maxZoneDepth * ZONE_HEIGHT;
    const [tooltip, setTooltip] = useState<{ x: number; y: number; text: React.JSX.Element } | null>(null);

    // Per-timestep metric values only — no colours. The tooltip needs a value for
    // whichever step is hovered, but colourising all of them cost one
    // `calculateLinkCongestionColor` call per step per row (4 × n_timesteps, ~780k
    // on a 196k-step report) to produce pixels that were then thrown away by
    // sub-pixel overdraw. Colours are now computed per drawn column instead. #1803.
    const metricValues = useMemo(() => {
        const worst: number[] = [];
        const utilization: number[] = [];
        const demand: number[] = [];
        const mcast: (number | undefined)[] = [];

        for (const timestep of timestepList) {
            const links = nocType
                ? timestep.link_demand.filter((linkData) => linkData[NPE_LINK.NOC_ID].startsWith(nocType))
                : timestep.link_demand;

            // Windowed loading (#861) supplies `link_demand` only for the visited
            // step; other steps fall back to the per-step scalar from the summary.
            // Known limitation: that scalar is the global (both-NOC) worst, and
            // non-visited `noc` aggregates are stubbed to 0, so with a NOC filter
            // active the heat rows for non-visited steps are approximate until the
            // summary carries per-NOC aggregates. Unfiltered view is exact.
            worst.push(getWorstLinkDemand(links, timestep.max_link_demand));

            const nocData = nocType ? timestep.noc?.[nocType] : undefined;
            utilization.push(nocData?.avg_link_util ?? timestep.avg_link_util);
            demand.push(nocData?.avg_link_demand ?? timestep.avg_link_demand);
            mcast.push(timestep.mcast_write_link_util);
        }

        return { worst, utilization, demand, mcast };
    }, [nocType, timestepList]);

    const dataSize = metricValues.worst.length;

    // One column per *device* pixel — the finest resolution the screen can actually
    // show. The heat bar is only redrawn on data/size/zone changes (the playhead is
    // a separate div), so resolution is cheap: it costs one pass over the values,
    // not per-scrub work. Going finer than a device pixel would put several rects
    // back on the same physical pixel, where they blend and hide spikes — exactly
    // the lossy overdraw that made 196k per-timestep rects both slow and wrong.
    // Each column is the MAX of the steps it covers, so spikes survive being
    // summarised, which is the point of a congestion heat bar. #1803
    const devicePixelRatio = window.devicePixelRatio || 1;
    const deviceWidth = Math.max(1, Math.round(canvasWidth * devicePixelRatio));
    const deviceHeight = Math.max(1, Math.round((HEATMAP_HEIGHT + canvasZoneHeight) * devicePixelRatio));
    const columnCount = Math.max(1, Math.min(deviceWidth, dataSize));

    // Reduction is separate from colouring so switching palettes doesn't rescan the
    // whole series — only the far smaller per-column result is recoloured.
    const columnValues = useMemo(
        () => [
            reduceToColumns(metricValues.worst, columnCount),
            reduceToColumns(metricValues.utilization, columnCount),
            reduceToColumns(metricValues.demand, columnCount),
            reduceToColumns(metricValues.mcast, columnCount),
        ],
        [metricValues, columnCount],
    );

    const heatColumns = useMemo(
        () =>
            columnValues.map((column) =>
                // A column with no data is drawn as an unknown demand, as an N/A multicast
                // value is.
                column.map((value) =>
                    calculateLinkCongestionColor(value ?? UNKNOWN_LINK_DEMAND, 0, altCongestionColors),
                ),
            ),
        [columnValues, altCongestionColors],
    );

    useEffect(() => {
        const canvas = heatmapCanvasRef.current;
        const ctx = canvas?.getContext('2d');
        if (!canvas || !ctx) {
            return;
        }

        // The backing store is dpr-scaled for resolution; this transform lets all the
        // drawing below stay in logical (canvasWidth) units, which is also the space
        // `hoverMap` rects are compared against on mouse move.
        ctx.setTransform(devicePixelRatio, 0, 0, devicePixelRatio, 0, 0);
        ctx.clearRect(0, 0, canvasWidth, HEATMAP_HEIGHT + canvasZoneHeight);

        const numLines = heatColumns.length;
        const rowHeight = HEATMAP_HEIGHT / numLines;
        const columnWidth = canvasWidth / columnCount;

        // A report with no timesteps has no heat rows to draw — zones below still do.
        if (dataSize > 0) {
            for (let row = 0; row < numLines; row++) {
                const y = row * rowHeight;
                const columns = heatColumns[row];
                let runStart = 0;

                // Coalesce neighbouring columns that resolved to the same colour into
                // one rect. Long idle stretches collapse to a handful of fills, and it
                // avoids per-column `fillStyle` churn. Runs abut exactly, so no rounding
                // is needed to avoid seams — a column is one device pixel wide.
                for (let col = 0; col < columnCount; col++) {
                    const isLast = col === columnCount - 1;
                    if (isLast || columns[col + 1] !== columns[runStart]) {
                        ctx.fillStyle = columns[runStart];
                        const x = runStart * columnWidth;
                        ctx.fillRect(x, y, (col + 1) * columnWidth - x, rowHeight);
                        runStart = col + 1;
                    }
                }
            }
        }

        const chunkWidth = dataSize > 0 ? canvasWidth / dataSize : 0;

        const groupBaseY = new Map<number, number>();
        {
            let yCursor = HEATMAP_HEIGHT;
            const seen = new Set<number>();

            for (const rootZone of zoneRanges.range) {
                const alreadySeen = seen.has(rootZone.groupIndex);
                if (!alreadySeen) {
                    seen.add(rootZone.groupIndex);
                    groupBaseY.set(rootZone.groupIndex, yCursor);

                    const rows = 1 + (rootZone.maxDepth ?? 0);
                    yCursor += rows * ZONE_HEIGHT;
                }
            }
        }

        const hovermap = new Map<string, Rect>();

        zoneRanges.range.forEach((range) => {
            const color = getKernelColor(range.proc);
            const baseY = groupBaseY.get(range.groupIndex)!;
            {
                const x = range.start * chunkWidth;
                const end = range.end * chunkWidth;
                const rect: Rect = { x, y: baseY, width: end - x, height: ZONE_HEIGHT - 1 };
                ctx.fillStyle = color;
                ctx.fillRect(rect.x, rect.y, rect.width, rect.height);
                hovermap.set(range.proc, rect);
            }
            if (range.zones.length > 0) {
                const zoneColor = '#fff000';
                range.zones.forEach((zone) => {
                    const x = zone.start * chunkWidth;
                    const end = zone.end * chunkWidth;
                    const y = baseY + zone.depth * ZONE_HEIGHT;
                    const rect: Rect = { x, y, width: end - x, height: ZONE_HEIGHT - 1 };
                    ctx.fillStyle = zoneColor;
                    ctx.fillRect(rect.x, rect.y, rect.width, rect.height);
                    hovermap.set(zone.id, rect);
                });
            }
        });

        setHoverMap(hovermap);
    }, [
        //
        heatColumns,
        columnCount,
        dataSize,
        canvasWidth,
        canvasZoneHeight,
        devicePixelRatio,
        zoneRanges,
    ]);

    // The playhead is a positioned div rather than a canvas layer, so a scrub costs
    // one element's layout + paint instead of clearing and repainting a full-width
    // canvas every tick. Percent-based so it needs no measurement and stays correct
    // as the timeline is resized.
    const playheadPercent = dataSize ? ((currentTimestep ?? 0) / dataSize) * 100 : 0;

    // Clamped because a pointer at the extreme right edge (reachable with a
    // fractional clientX under browser zoom) yields `dataSize`, and an out-of-range
    // timestep throws during NPEView's render. #1803
    const timestepAt = (clientX: number, rect: DOMRect): number =>
        Math.min(dataSize - 1, Math.max(0, Math.floor(((clientX - rect.left) / rect.width) * dataSize)));

    const handleTimelineClick = (event: React.MouseEvent<HTMLDivElement>) => {
        const stack = stackRef.current;
        if (stack && dataSize) {
            navigationCallback(timestepAt(event.clientX, stack.getBoundingClientRect()));
        }
    };
    const handleMouseMove = (event: React.MouseEvent<HTMLDivElement>) => {
        const stack = stackRef.current;
        if (stack && dataSize) {
            const rect = stack.getBoundingClientRect();
            // `hoverMap` rects are in canvas-pixel space, so scale the pointer into
            // it for zone hit-testing while the index stays in CSS space.
            const scaleX = canvasWidth / rect.width;
            const mouseX = (event.clientX - rect.left) * scaleX;
            const hoveredIndex = timestepAt(event.clientX, rect);
            const y = event.clientY - rect.top;
            const x = mouseX;

            const zoneArea = y > HEATMAP_HEIGHT;

            const zoneConversionRatio = useTimesteps ? 1 : cyclesPerTimestep;
            const units = useTimesteps ? 'Timestep' : 'Cycle';

            if (hoveredIndex > -1) {
                const congestionHoverCondition = !zoneArea;
                const hoveredZone = Array.from(hoverMap.entries()).find(([_, r]) => {
                    return y >= r.y && y <= r.y + r.height && x >= r.x && x <= r.x + r.width;
                });
                if (!congestionHoverCondition && hoveredZone === undefined) {
                    setTooltip(null);
                    return;
                }

                // Colours for the hovered step only — four calls, versus
                // colourising every step up front.
                const swatch = (value: number | undefined) =>
                    calculateLinkCongestionColor(value ?? UNKNOWN_LINK_DEMAND, 0, altCongestionColors);
                const worstValue = metricValues.worst[hoveredIndex];
                const utilizationValue = metricValues.utilization[hoveredIndex];
                const demandValue = metricValues.demand[hoveredIndex];
                const mcastValue = metricValues.mcast[hoveredIndex];

                setTooltip({
                    x,
                    y: 0,
                    text: (
                        <div className='congestion-heatmap-tooltip'>
                            <h3>
                                {units} {hoveredIndex * zoneConversionRatio}
                            </h3>
                            {nocType !== null && <div>Selected {nocType}</div>}
                            {congestionHoverCondition && (
                                <>
                                    <div>
                                        <span
                                            className='color-square'
                                            style={{ backgroundColor: swatch(worstValue) }}
                                        />{' '}
                                        Max Demand (busiest link):{' '}
                                        {worstValue > UNKNOWN_LINK_DEMAND
                                            ? `${formatPercentage(worstValue, 3)}`
                                            : 'N/A'}
                                    </div>
                                    <div>
                                        <span
                                            className='color-square'
                                            style={{ backgroundColor: swatch(utilizationValue) }}
                                        />
                                        {` Avg Utilization: ${formatPercentage(utilizationValue, 3)}`}
                                    </div>
                                    <div>
                                        <span
                                            className='color-square'
                                            style={{ backgroundColor: swatch(demandValue) }}
                                        />
                                        {` Avg Demand: ${formatPercentage(demandValue, 3)}`}
                                    </div>

                                    <div>
                                        <span
                                            className='color-square'
                                            style={{ backgroundColor: swatch(mcastValue) }}
                                        />
                                        {` Multicast Utilization:`}{' '}
                                        {mcastValue !== undefined ? `${formatPercentage(mcastValue, 3)}` : 'N/A'}
                                    </div>
                                    <div className='npe-source-note'>{TIMELINE_FIGURES_NOTE}</div>
                                </>
                            )}
                            {hoveredZone &&
                                (() => {
                                    const [id] = hoveredZone;
                                    return <div>{id}</div>;
                                })()}
                        </div>
                    ),
                });
            } else {
                setTooltip(null);
            }
        }
    };

    const handleMouseLeave = () => {
        setTooltip(null);
    };

    return (
        // The tooltip's Blueprint target lives inside this relative, fixed-height
        // wrapper on purpose: as an inline element it would otherwise force its own
        // line box above the block canvas stack and shove the timeline down when it
        // mounts on hover. Contained here (canvases are absolute), it can't reflow
        // anything, and the absolute anchor is positioned relative to the timeline.
        // eslint-disable-next-line jsx-a11y/click-events-have-key-events,jsx-a11y/no-static-element-interactions
        <div
            className='npe-timeline-canvas-stack'
            ref={stackRef}
            style={{ position: 'relative', width: '100%', height: `${HEATMAP_HEIGHT + canvasZoneHeight}px` }}
            onMouseMove={handleMouseMove}
            onMouseLeave={handleMouseLeave}
            onClick={handleTimelineClick}
        >
            <canvas
                style={{ position: 'absolute', top: 0, left: 0, width: '100%', height: '100%' }}
                ref={heatmapCanvasRef}
                width={deviceWidth}
                height={deviceHeight}
            />
            <div
                className='npe-timeline-playhead'
                style={{ left: `${playheadPercent}%` }}
            />
            {tooltip && (
                <Tooltip
                    content={tooltip.text}
                    position={PopoverPosition.TOP}
                    hoverOpenDelay={0}
                    hoverCloseDelay={0}
                    isOpen
                    usePortal
                    minimal
                    modifiers={{
                        offset: {
                            enabled: true,
                            options: {
                                offset: [tooltip.x, HEATMAP_HEIGHT + canvasZoneHeight + 30],
                            },
                        },
                    }}
                >
                    <div
                        className='timeline-tooltip-anchor'
                        style={{
                            left: `${tooltip.x}px`,
                        }}
                    />
                </Tooltip>
            )}
        </div>
    );
};

export default NPETimelineComponent;
