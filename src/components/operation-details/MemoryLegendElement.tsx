// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import React from 'react';
import classNames from 'classnames';
import { Icon, Tooltip } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { useAtomValue } from 'jotai';
import { DeviceOperationLayoutTypes, FragmentationEntry, MarkerType, MarkerTypeLabel } from '../../model/APIData';
import { OperationDetails } from '../../model/OperationDetails';
import { getBufferColor, getTensorColor } from '../../functions/colorGenerator';
import { formatMemorySize, prettyPrintAddress } from '../../functions/math';
import { getCoreCountLabel, getDeviceCountLabel, toReadableShape, toReadableType } from '../../functions/formatting';
import 'styles/components/MemoryLegendElement.scss';
import { L1_SMALL_MARKER_COLOR, L1_START_MARKER_COLOR } from '../../definitions/PlotConfigurations';
import { selectedBufferColourAtom, showHexAtom } from '../../store/app';
import { StringBufferType, StringBufferTypeLabel, toBufferType } from '../../model/BufferType';
import { isAddressRangeOutOfL1Zoom } from '../../functions/isAddressRangeVisibleInL1Zoom';
import { TensorDeallocationReport } from '../../model/BufferSummary';
import { getLateDeallocationSummary } from '../../functions/lateDeallocation';
import { TEST_IDS } from '../../definitions/TestIds';
import { KEEPS_BUFFER_FOCUS_CLASS } from '../../definitions/BufferFocus';
import LateDeallocationGlyph from '../LateDeallocationGlyph';

const LEGEND_AXIS_MARKER_COLORS: Partial<Record<MarkerType, string>> = {
    [MarkerType.L1_SMALL]: L1_SMALL_MARKER_COLOR,
    [MarkerType.L1_START]: L1_START_MARKER_COLOR,
};

interface MemoryLegendElementProps {
    chunk: FragmentationEntry;
    memSize: number;
    selectedTensorAddress: number | null;
    operationDetails: OperationDetails;
    onLegendClick: (selectedTensorAddress: number, tensorId?: number, colorVariance?: number) => void;
    colorVariance?: number | undefined; // color uniqueness for the CB color
    bufferType?: StringBufferType;
    layout?: DeviceOperationLayoutTypes;
    isMultiDeviceBuffer?: boolean;
    isGroupHeader?: boolean;
    className?: string;
    numCores?: number;
    userL1ZoomRange?: [number, number];
    /**
     * `true` for `globally_allocated=1` CBs (#1651). Renders the swatch as
     * outline-only and tags the row with a "Globally allocated" marker so it
     * reads as a tensor view rather than a fresh allocation.
     */
    isGloballyAllocated?: boolean;
    deviceCount?: number;
    /**
     * The tensor at this row held past its last use. Resolved by the caller,
     * which knows the row's memory space — the report only describes L1 (#1862).
     */
    lateDeallocation?: TensorDeallocationReport;
}

export const MemoryLegendElement = ({
    // no wrap eslint
    chunk,
    memSize,
    selectedTensorAddress,
    operationDetails,
    onLegendClick,
    colorVariance,
    bufferType,
    layout,
    isMultiDeviceBuffer = false,
    className,
    numCores,
    userL1ZoomRange,
    isGloballyAllocated = false,
    deviceCount = 1,
    lateDeallocation,
}: MemoryLegendElementProps) => {
    const showHex = useAtomValue(showHexAtom);
    const selectedBufferColour = useAtomValue(selectedBufferColourAtom);
    const legendMarkerColor =
        chunk.markerType !== undefined ? (LEGEND_AXIS_MARKER_COLORS[chunk.markerType] ?? null) : null;
    const isLegendMarker = legendMarkerColor !== null;

    const Component = chunk.empty || isLegendMarker ? 'div' : 'button';
    const emptyChunkLabel = (
        <>
            <span>Empty space </span>
            {chunk.largestEmpty && (
                <Tooltip content='Largest empty memory space'>
                    <Icon
                        size={14}
                        icon={IconNames.SMALL_INFO_SIGN}
                    />
                </Tooltip>
            )}
        </>
    );

    // `tensorId` was resolved within the chunk's own memory space. Rows without
    // one look the tensor up in the row's memory space when it names one; CB rows
    // name none and fall back to the address-only lookup. #2078
    const derivedTensor =
        (chunk.tensorId !== undefined ? operationDetails.tensorListById.get(chunk.tensorId) : undefined) ??
        operationDetails.getTensorForNode(chunk.address, toBufferType(bufferType) ?? undefined);
    const isPerCoreBuffer = bufferType !== StringBufferType.DRAM && bufferType !== StringBufferType.SYSTEM_MEMORY;
    const numCoresLabel = isPerCoreBuffer && numCores && numCores > 0 ? getCoreCountLabel(numCores) : '';
    const deviceCountLabel = deviceCount > 1 ? getDeviceCountLabel(deviceCount) : '';
    // Joined so the cell renders nothing at all when neither applies, rather than an
    // empty span that would still take the description cell's leading gap.
    const multiplierLabels = [numCoresLabel, deviceCountLabel].filter(Boolean).join(' ');

    const resolvedColour =
        chunk.tensorId || derivedTensor
            ? getTensorColor(chunk.tensorId) || getTensorColor(derivedTensor?.id)
            : getBufferColor(chunk.address + (colorVariance || 0));
    // Aliased CBs (#1651) swap fill for border so the row still carries the
    // colour signal but reads as a tensor view rather than a fresh allocation.
    // We keep the original `memorySquare` shape for the non-aliased path so
    // the `isMatchingBufferColour` comparison downstream stays unchanged.
    const memorySquare = {
        ...(!chunk.empty &&
            !isLegendMarker && {
                backgroundColor: isGloballyAllocated ? 'transparent' : resolvedColour,
                ...(isGloballyAllocated && resolvedColour ? { borderColor: resolvedColour } : {}),
            }),
        ...(Number.isNaN(chunk.address) && { backgroundColor: 'white' }),
    };

    // One string for the tooltip and the accessible name, which were separate ternaries
    // spelling the same fact differently. Deliberately short: this sits beside a dense
    // column of addresses and sizes, and a sentence long enough to explain the concept
    // covers the rows underneath it. #2032
    const globallyAllocatedDescription = derivedTensor
        ? `Aliased to Tensor ${derivedTensor.id} ${toReadableShape(derivedTensor.shape)} ${toReadableType(derivedTensor.dtype)}`
        : `Aliased to tensor @ ${prettyPrintAddress(chunk.address, memSize, showHex)}`;

    const lateDeallocationSummary =
        lateDeallocation && !chunk.empty && !isLegendMarker ? getLateDeallocationSummary([lateDeallocation]) : null;

    const isMatchingBufferColour = isGloballyAllocated
        ? resolvedColour === selectedBufferColour
        : memorySquare.backgroundColor === selectedBufferColour;
    const chunkSize = chunk.size ?? 0;
    const isOutOfL1ZoomRange =
        !isLegendMarker &&
        !Number.isNaN(chunk.address) &&
        chunkSize > 0 &&
        isAddressRangeOutOfL1Zoom(chunk.address, chunk.address + chunkSize, userL1ZoomRange);

    let legendSwatch: React.ReactNode;
    if (isLegendMarker) {
        legendSwatch = (
            <div
                className='legend-marker-swatch'
                style={{ '--legend-marker-color': legendMarkerColor } as React.CSSProperties}
            />
        );
    } else if (chunk.empty) {
        legendSwatch = <div className='legend-empty-swatch' />;
    } else {
        legendSwatch = (
            <div
                className={classNames('memory-color-block', { 'memory-color-block-outline': isGloballyAllocated })}
                style={memorySquare}
            />
        );
    }

    return (
        <Component
            key={chunk.address}
            className={classNames(
                'legend-item',
                // Plain rows too: the legend is where a focus is picked, so a click on it is no click away. #2042
                KEEPS_BUFFER_FOCUS_CLASS,
                {
                    button: !chunk.empty && !isLegendMarker,
                    active: selectedTensorAddress === chunk.address && isMatchingBufferColour,
                    dimmed:
                        isOutOfL1ZoomRange ||
                        (selectedBufferColour !== null &&
                            selectedTensorAddress !== null &&
                            (selectedTensorAddress !== chunk.address || !isMatchingBufferColour)),
                    'extra-info': bufferType || layout,
                    'globally-allocated': isGloballyAllocated,
                },
                className,
            )}
            {...(!chunk.empty && !isLegendMarker
                ? {
                      type: 'button',
                      // Fall back to the tensor resolved from the address, because the row's
                      // own colour already does: `resolvedColour` reads `derivedTensor.id`
                      // when the chunk carries no `tensorId`, while the click sent
                      // `undefined` and made `updateBufferFocus` derive a colour from the
                      // address instead. The two never matched, so `isMatchingBufferColour`
                      // was false and the row dimmed itself while a toast claimed it was
                      // selected. Device Operations builds CB chunks as `{address, size}`,
                      // so every CB row whose address resolves a tensor took that path —
                      // 16 of the 20 globally allocated rows on resnet50_may08 op 13. #2032
                      onClick: () => onLegendClick(chunk.address, chunk.tensorId ?? derivedTensor?.id, colorVariance),
                  }
                : {})}
        >
            {legendSwatch}
            <div className='format-numbers monospace'>
                {!Number.isNaN(chunk.address) ? prettyPrintAddress(chunk.address, memSize, showHex) : 'N/A'}
            </div>
            <div
                className='format-numbers monospace nowrap'
                data-testid={TEST_IDS.MEMORY_LEGEND_SIZE}
            >
                {isLegendMarker && chunk.markerType ? (
                    MarkerTypeLabel[chunk.markerType]
                ) : (
                    <>
                        {formatMemorySize(chunk.size, 2)}
                        {isGloballyAllocated && (
                            <Tooltip
                                // Blueprint measures this wrapper to place the tooltip, so
                                // anything that moves the icon has to move the wrapper with
                                // it. Device Operations positions the marker into a reserved
                                // slot, and doing that to the inner span collapsed the
                                // wrapper to 0x0 twelve pixels away — the tooltip anchored
                                // to a point nobody was pointing at. #2032
                                className='globally-allocated-anchor'
                                content={globallyAllocatedDescription}
                            >
                                <span
                                    className='globally-allocated-marker'
                                    aria-label={globallyAllocatedDescription}
                                >
                                    <Icon
                                        icon={IconNames.LINK}
                                        size={11}
                                    />
                                    <span className='globally-allocated-marker-label'>Globally allocated</span>
                                </span>
                            </Tooltip>
                        )}
                    </>
                )}
            </div>
            <div className='legend-description'>
                {/* The multipliers live here rather than beside the size, which is
                    right-aligned: a cell holding "8 KiB x 32 devices" right-aligns the
                    whole string, so the size drifts left and stops lining up with the
                    plain sizes above and below it. #1879 */}
                {multiplierLabels && <span className='legend-multipliers monospace'>{multiplierLabels}</span>}
                {/* Here rather than beside the size for the same reason as the multipliers. */}
                {lateDeallocationSummary && (
                    // The accessible name sits on the span rather than the tooltip,
                    // whose `aria-describedby` only exists while it is open.
                    <Tooltip
                        // The tooltip's wrapper is the flex item, so it is what has to
                        // keep its width when the description text is clipped.
                        className='late-dealloc-marker-anchor'
                        content={lateDeallocationSummary}
                    >
                        <span
                            className='late-dealloc-marker'
                            role='img'
                            aria-label={lateDeallocationSummary}
                            data-testid={`${TEST_IDS.LATE_DEALLOC_LEGEND_MARKER}-${chunk.address}`}
                        >
                            <LateDeallocationGlyph />
                        </span>
                    </Tooltip>
                )}
                {/* Wrapped rather than left as bare text: an unwrapped child of a flex
                    container becomes an anonymous flex item, which cannot receive
                    `text-overflow`, so this clipped mid-glyph instead of ellipsising. */}
                {!isMultiDeviceBuffer && !chunk.empty && derivedTensor && (
                    <span className='legend-description-text'>
                        {derivedTensor.operationIdentifier} {derivedTensor.operationIdentifier && ':'} Tensor{' '}
                        {derivedTensor.id}
                    </span>
                )}
                {!isMultiDeviceBuffer && chunk.empty && (
                    <span className='legend-description-text'>{emptyChunkLabel}</span>
                )}
            </div>
            {(bufferType || layout) && (
                <div className='extra-info-slot'>
                    {bufferType && <span className='monospace'>{StringBufferTypeLabel[bufferType]} </span>}
                    {layout && <span className='monospace'>{DeviceOperationLayoutTypes[layout]}</span>}
                </div>
            )}
            <div className='shape-info-slot'>
                {derivedTensor && (
                    <>
                        {toReadableShape(derivedTensor.shape)} &nbsp; {toReadableType(derivedTensor.dtype)}
                        {isMultiDeviceBuffer && ` Device ${chunk?.device_id ?? derivedTensor.device_id}`}
                    </>
                )}
            </div>
        </Component>
    );
};
