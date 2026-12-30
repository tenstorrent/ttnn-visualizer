// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Suspense, useEffect, useState } from 'react';
import { Button, ButtonGroup, ButtonVariant, Intent, RangeSlider, Size, Switch } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { useAtom } from 'jotai';
import classNames from 'classnames';
import {
    useGetL1BankCount,
    useGetL1SmallMarker,
    useGetL1StartMarker,
    useGetTensorDeallocationReportByOperation,
    useOperationDetails,
    useOperationRecords,
    usePreviousOperationDetails,
    useTensors,
} from '../../hooks/useAPI';
import 'styles/components/OperationDetailsComponent.scss';
import StackTrace from './StackTrace';
import OperationDetailsNavigation from '../OperationDetailsNavigation';
import { OperationDetails, OperationMemoryConfig } from '../../model/OperationDetails';
import { L1RenderZoomoutConfiguration } from '../../definitions/PlotConfigurations';
import { PlotMouseEventCustom } from '../../model/PlotData';
import {
    isFullStackTraceAtom,
    renderMemoryLayoutAtom,
    showDeallocationReportAtom,
    showHexAtom,
    showMemoryRegionsAtom,
} from '../../store/app';
import ProducerConsumersData from './ProducerConsumersData';
import isValidNumber from '../../functions/isValidNumber';
import TensorVisualisationComponent from '../tensor-sharding-visualization/TensorVisualisationComponent';
import GlobalSwitch from '../GlobalSwitch';
import LateDeallocationControl from '../LateDeallocationControl';
import CircularBufferControl from './CircularBufferControl';
import { BufferType } from '../../model/BufferType';
import DRAMPlots from './DRAMPlots';
import L1Plots from './L1Plots';
import { lazyWithReload, prefetchChunk } from '../../libs/lazyWithReload';
import TensorDetailsList from './TensorDetailsList';
import OperationArguments from '../OperationArguments';
import DeviceOperationsFullRender from './DeviceOperationsFullRender';
import OperationAllocationFailureCallout from './OperationAllocationFailureCallout';
import useBufferFocus from '../../hooks/useBufferFocus';
import useBufferFocusDismissal from '../../hooks/useBufferFocusDismissal';
import { StackTraceLanguage } from '../../definitions/StackTrace';
import { L1_DEFAULT_MEMORY_SIZE } from '../../definitions/L1MemorySize';
import { KEEPS_BUFFER_FOCUS_CLASS } from '../../definitions/BufferFocus';
import MemoryPlotRenderer from './MemoryPlotRenderer';
import { getCircularBufferNote } from '../../functions/circularBufferNote';
import { getMemoryAddress } from '../../functions/math';
import { formatOperationIdLabel } from '../../functions/formatting';
import {
    getOperationLateDeallocationAvailability,
    getOperationLateDeallocationCount,
} from '../../functions/lateDeallocation';
import useMemoryZoomRange from '../../hooks/useMemoryZoomRange';
import RemountOnResize from '../RemountOnResize';

// vis-network is only needed once the device operations graph opens, so it loads then. #2459
const loadDeviceOperationsGraph = () => import('./DeviceOperationsGraphComponent');
const GraphComponent = lazyWithReload(loadDeviceOperationsGraph);

// Warms the chunk when the pointer or focus reaches the button
const prefetchDeviceOperationsGraph = () => prefetchChunk(loadDeviceOperationsGraph);

interface GraphLoadingSignalProps {
    onLoadingChange: (isLoading: boolean) => void;
}

// Rendered while the graph's chunk loads, so the button can show it is working: a touch, or a click
// faster than the fetch, otherwise gets no response until the dialog appears.
function GraphLoadingSignal({ onLoadingChange }: GraphLoadingSignalProps) {
    useEffect(() => {
        onLoadingChange(true);

        return () => onLoadingChange(false);
    }, [onLoadingChange]);

    return null;
}

interface OperationDetailsProps {
    operationId: number;
}

interface ZoomMemoryChunk {
    address: number;
    size: number;
}

const OperationDetailsComponent = ({ operationId }: OperationDetailsProps) => {
    const [renderMemoryLayoutPattern, setRenderMemoryLayout] = useAtom(renderMemoryLayoutAtom);
    const [showHex, setShowHex] = useAtom(showHexAtom);
    const [showMemoryRegions, setShowMemoryRegions] = useAtom(showMemoryRegionsAtom);
    const [showFullStackTrace, setShowFullStackTrace] = useAtom(isFullStackTraceAtom);
    const [showDeallocationReport, setShowDeallocationReport] = useAtom(showDeallocationReportAtom);
    const { selectedTensorId, selectedAddress, updateBufferFocus } = useBufferFocus();

    const [zoomedInViewMainMemory, setZoomedInViewMainMemory] = useState(false);
    const [showCircularBuffer, setShowCircularBuffer] = useState(false);
    const [showL1Small, setShowL1Small] = useState(false);
    const [tensixFullVisualisationOpen, setTensixFullVisualisationOpen] = useState(false);
    const [tensixIOVisualisationOpen, setTensixIOVisualisationOpen] = useState(false);
    const [deviceOperationsGraphOpen, setDeviceOperationsGraphOpen] = useState(false);
    const [isDeviceOperationsGraphLoading, setIsDeviceOperationsGraphLoading] = useState(false);
    const [isL1Active, setIsL1Active] = useState(true);
    const [isDramActive, setIsDramActive] = useState(false);

    const { data: operations } = useOperationRecords();
    const l1start = useGetL1StartMarker();
    const l1end = useGetL1SmallMarker();
    const l1BankCount = useGetL1BankCount();
    // TEMP (#1291): fetch L1_Small tensors separately while tt-metal does not emit
    // input_tensors/output_tensors for them. Drop this and the constructor argument
    // below once proper producer/consumer reporting is in place.
    const { data: l1SmallTensors } = useTensors(BufferType.L1_SMALL);

    const {
        operationDetails: { data: operationDetails, isLoading, status },
    } = useOperationDetails(operationId);
    const { data: previousOperationDetails, isLoading: isPrevLoading } =
        usePreviousOperationDetails(operationId).operationDetails;
    useBufferFocusDismissal();

    const operation = operations?.find((op) => op.id === operationId);
    const operationLabel = operation
        ? formatOperationIdLabel(operationId, operation.name, operation.operationFileIdentifier)
        : '';
    const {
        lateDeallocationsByOperation,
        status: lateDeallocationStatus,
        operationRange: lateDeallocationRange,
    } = useGetTensorDeallocationReportByOperation();
    const hasOperationDetails =
        !isLoading && !isPrevLoading && !!operationDetails && !!previousOperationDetails && !!operations;

    let details: OperationDetails | null = null;
    let previousDetails: OperationDetails | null = null;
    let l1MemoryData: ReturnType<OperationDetails['memoryData']> | null = null;
    let memorySizeL1 = L1_DEFAULT_MEMORY_SIZE;
    let memory: ZoomMemoryChunk[] = [];

    if (hasOperationDetails) {
        const deallocationReport = lateDeallocationsByOperation.get(operationId) ?? [];
        const memoryConfig: OperationMemoryConfig = { l1start, l1end, l1BankCount };

        details = new OperationDetails(
            operationDetails,
            operations,
            deallocationReport,
            memoryConfig,
            {
                renderPattern: renderMemoryLayoutPattern,
                lateDeallocation: showDeallocationReport,
                showHex,
            },
            l1SmallTensors ?? [],
        );

        previousDetails = new OperationDetails(
            previousOperationDetails,
            operations,
            [],
            memoryConfig,
            undefined,
            l1SmallTensors ?? [],
        );

        l1MemoryData = details.memoryData();
        memorySizeL1 = details.memorySizeL1;
        memory = l1MemoryData.memory;
    }

    const { plotZoomRangeMin, plotZoomRangeMax, zoomRangeStart, zoomRangeEnd, handleSetZoomRange } = useMemoryZoomRange(
        {
            operationId,
            memorySizeL1,
            memory,
        },
    );

    if (!hasOperationDetails || !details || !previousDetails || !l1MemoryData) {
        return (
            <>
                <OperationDetailsNavigation
                    operationId={operationId}
                    isLoading={isLoading}
                />
                <OperationAllocationFailureCallout operation={operationDetails ?? null} />
                {status === 'error' && <h3 className='not-found-message'>Operation {operationId} not found</h3>}
            </>
        );
    }
    const l1Small = details.memoryData(BufferType.L1_SMALL);
    // This view renders before the buffers that the report is built from arrive,
    // and can step outside the range it covers, so the count can be unknown here.
    const lateDeallocation = getOperationLateDeallocationCount(
        details.lateDeallocationCount,
        getOperationLateDeallocationAvailability({
            status: lateDeallocationStatus,
            operationRange: lateDeallocationRange,
            operationId,
        }),
    );
    const { cbChartDataByOperation, chartData } = l1MemoryData;

    // Every buffer and tensor focus on this page is a click, so each records a drill-down;
    // focus records nothing unless asked, so one place keeps the five callers from drifting.
    const focusBufferFromClick = (address?: number, tensorId?: number, colorVariance?: number): void => {
        updateBufferFocus(address, tensorId, colorVariance, { recordDrilldown: true });
    };

    const onDramDeltaClick = (event: Readonly<PlotMouseEventCustom>): void => {
        const { address, tensor } = event.points[0].data.memoryData;
        focusBufferFromClick(address, tensor?.id);
    };

    const onDramBufferClick = (event: Readonly<PlotMouseEventCustom>): void => {
        const { address, tensor } = event.points[0].data.memoryData;
        focusBufferFromClick(address, tensor?.id);
    };

    const onBufferClick = (event: Readonly<PlotMouseEventCustom>): void => {
        // TODO: Find a more robust way to determine if the click should not produce a toast
        const { hovertemplate } = event.points[0].data;
        const isCBSummary = typeof hovertemplate === 'string' && hovertemplate.includes('CBs Summary');
        const { address, tensor, colorVariance } = event.points[0].data.memoryData;

        if (!isCBSummary) {
            focusBufferFromClick(address, tensor?.id, colorVariance);
        }
    };

    const inputOutputList = details.inputs.concat(details.outputs);
    const inputOutputAddressList: string = inputOutputList.map((tensor) => tensor.address).join(',');
    return (
        <>
            <OperationDetailsNavigation
                operationId={operationId}
                isLoading={isLoading}
            />
            <OperationAllocationFailureCallout operation={operationDetails ?? null} />

            <div className='operation-details-component'>
                {!isLoading && isValidNumber(operationDetails?.id) ? (
                    <>
                        {details.stack_trace && (
                            <StackTrace
                                stackTrace={details.stack_trace}
                                stackTraceSourceFileId={operationDetails?.stack_trace_source_file_id ?? null}
                                language={StackTraceLanguage.PYTHON}
                                isInitiallyExpanded={showFullStackTrace}
                                onExpandChange={() => setShowFullStackTrace(!showFullStackTrace)}
                                recordsExpansion
                            />
                        )}
                        <div className='chart-controls'>
                            <ButtonGroup>
                                <Button
                                    intent={isL1Active ? Intent.SUCCESS : Intent.NONE}
                                    onClick={() => setIsL1Active(!isL1Active)}
                                    icon={isL1Active ? IconNames.EYE_OPEN : IconNames.EYE_OFF}
                                >
                                    L1 Memory
                                </Button>
                                <Button
                                    intent={isDramActive ? Intent.SUCCESS : Intent.NONE}
                                    onClick={() => setIsDramActive(!isDramActive)}
                                    icon={isDramActive ? IconNames.EYE_OPEN : IconNames.EYE_OFF}
                                >
                                    DRAM
                                </Button>
                            </ButtonGroup>
                        </div>

                        <div className='controls'>
                            <Switch
                                label='Buffer zoom'
                                checked={zoomedInViewMainMemory}
                                onChange={() => {
                                    // if (!zoomedInViewMainMemory) {
                                    //     setZoomRangeStart(plotZoomRangeStart);
                                    //     setZoomRangeEnd(plotZoomRangeEnd);
                                    // }
                                    setZoomedInViewMainMemory(!zoomedInViewMainMemory);
                                }}
                            />
                            <CircularBufferControl
                                note={getCircularBufferNote(details.raw_device_operations, !!operationDetails?.error)}
                                checked={showCircularBuffer}
                                disabled={cbChartDataByOperation.size === 0}
                                onChange={() => {
                                    setShowCircularBuffer(!showCircularBuffer);
                                }}
                            />
                            <LateDeallocationControl
                                count={lateDeallocation.count}
                                countSummary={lateDeallocation.summary}
                                checked={showDeallocationReport}
                                onChange={() => {
                                    setShowDeallocationReport(!showDeallocationReport);
                                }}
                            />
                            <GlobalSwitch
                                label='Tensor memory layout overlay'
                                checked={renderMemoryLayoutPattern}
                                onChange={() => {
                                    setRenderMemoryLayout(!renderMemoryLayoutPattern);
                                }}
                            />

                            <Switch
                                label={!showL1Small ? 'Show L1 Small' : 'Hide L1 Small'}
                                checked={showL1Small}
                                disabled={l1Small.condensed.size === 0}
                                onChange={() => {
                                    setShowL1Small(!showL1Small);
                                }}
                            />

                            <GlobalSwitch
                                label='Use Hex'
                                checked={showHex}
                                onChange={() => {
                                    setShowHex(!showHex);
                                }}
                            />
                            <GlobalSwitch
                                label='Memory regions'
                                checked={showMemoryRegions}
                                onChange={() => {
                                    setShowMemoryRegions(!showMemoryRegions);
                                }}
                            />
                        </div>

                        {!isL1Active && !isDramActive && (
                            <p className='no-buffer-type-selected'>No buffer types selected.</p>
                        )}

                        {selectedTensorId ? (
                            <ProducerConsumersData
                                selectedTensor={
                                    inputOutputList.find((t) => t.id === selectedTensorId) ||
                                    details.tensorListById.get(selectedTensorId) ||
                                    details.getTensorForAddress(selectedAddress ?? 0)
                                }
                                details={details}
                                operationId={operationId}
                            />
                        ) : null}

                        {isL1Active && operation && (
                            <>
                                <h3>L1 Memory</h3>

                                <ButtonGroup className='core-view-buttons'>
                                    <Button
                                        className='right-icon-small'
                                        text='All allocations per core'
                                        icon={IconNames.LAYOUT_GRID}
                                        onClick={() => {
                                            setTensixFullVisualisationOpen(true);
                                        }}
                                        disabled={tensixFullVisualisationOpen}
                                        intent={Intent.PRIMARY}
                                        endIcon={IconNames.OPEN_APPLICATION}
                                    />

                                    <Button
                                        className='right-icon-small'
                                        text='Input/Output allocations per core'
                                        icon={IconNames.FLOW_REVIEW}
                                        onClick={() => {
                                            setTensixIOVisualisationOpen(true);
                                        }}
                                        disabled={tensixIOVisualisationOpen}
                                        intent={Intent.PRIMARY}
                                        endIcon={IconNames.OPEN_APPLICATION}
                                    />
                                </ButtonGroup>

                                <>
                                    {tensixIOVisualisationOpen && (
                                        <TensorVisualisationComponent
                                            title={`${operationLabel} inputs/outputs`}
                                            operationId={operationId}
                                            address={inputOutputAddressList}
                                            bufferType={BufferType.L1}
                                            plotZoomRange={[zoomRangeStart, zoomRangeEnd]}
                                            isOpen={tensixIOVisualisationOpen}
                                            onClose={() => setTensixIOVisualisationOpen(false)}
                                            tensorByAddress={details.tensorListByAddress}
                                        />
                                    )}
                                    {tensixFullVisualisationOpen && (
                                        <TensorVisualisationComponent
                                            title={`${operationLabel} detailed memory report`}
                                            operationId={operationId}
                                            bufferType={BufferType.L1}
                                            plotZoomRange={[zoomRangeStart, zoomRangeEnd]}
                                            isOpen={tensixFullVisualisationOpen}
                                            onClose={() => setTensixFullVisualisationOpen(false)}
                                            tensorByAddress={details.tensorListByAddress}
                                        />
                                    )}

                                    <div
                                        // Not a <label>: it would activate the reset button on any click (#2150).
                                        className={classNames('memory-zoom-range-label', KEEPS_BUFFER_FOCUS_CLASS, {
                                            disabled: !zoomedInViewMainMemory,
                                        })}
                                    >
                                        L1 memory zoom range
                                        <Button
                                            aria-label='Reset L1 memory zoom range'
                                            className='memory-zoom-range-reset'
                                            disabled={
                                                !zoomedInViewMainMemory ||
                                                (plotZoomRangeMin === zoomRangeStart &&
                                                    plotZoomRangeMax === zoomRangeEnd)
                                            }
                                            size={Size.SMALL}
                                            variant={ButtonVariant.MINIMAL}
                                            icon={IconNames.RESET}
                                            intent={Intent.WARNING}
                                            onClick={() => {
                                                handleSetZoomRange(plotZoomRangeMin, plotZoomRangeMax);
                                            }}
                                        />
                                        {!zoomedInViewMainMemory && '(Requires buffer zoom to be enabled)'}
                                    </div>

                                    <MemoryPlotRenderer
                                        className={classNames('l1-memory-renderer zoom-reference', {
                                            disabled: !zoomedInViewMainMemory,
                                        })}
                                        plotZoomRange={[plotZoomRangeMin, plotZoomRangeMax]}
                                        chartDataList={[chartData]}
                                        isZoomedIn={zoomedInViewMainMemory}
                                        memoryZoomEnd={memorySizeL1}
                                        configuration={L1RenderZoomoutConfiguration}
                                    />
                                    <RemountOnResize className='zoom-range-wrap'>
                                        <RangeSlider
                                            min={plotZoomRangeMin}
                                            max={plotZoomRangeMax}
                                            disabled={!zoomedInViewMainMemory}
                                            intent={Intent.WARNING}
                                            labelStepSize={
                                                (plotZoomRangeMax - plotZoomRangeMin) / 3 || L1_DEFAULT_MEMORY_SIZE
                                            }
                                            labelRenderer={(value) => getMemoryAddress(value, showHex)}
                                            value={[zoomRangeStart, zoomRangeEnd]}
                                            onChange={(value: number[]) => {
                                                handleSetZoomRange(value[0], value[1]);
                                            }}
                                            className='memory-zoom-range'
                                        />
                                    </RemountOnResize>

                                    <L1Plots
                                        operationDetails={details}
                                        previousOperationDetails={previousDetails}
                                        zoomedInViewMainMemory={zoomedInViewMainMemory}
                                        plotZoomRangeStart={zoomRangeStart}
                                        plotZoomRangeEnd={zoomRangeEnd}
                                        showCircularBuffer={showCircularBuffer}
                                        showL1Small={showL1Small}
                                        onBufferClick={onBufferClick}
                                        onLegendClick={focusBufferFromClick}
                                    />
                                </>
                            </>
                        )}

                        {isDramActive && (
                            <>
                                <h3>DRAM</h3>

                                <DRAMPlots
                                    operationDetails={details}
                                    previousOperationDetails={previousDetails}
                                    zoomedInViewMainMemory={zoomedInViewMainMemory}
                                    onDramBufferClick={onDramBufferClick}
                                    onDramDeltaClick={onDramDeltaClick}
                                    onLegendClick={focusBufferFromClick}
                                />
                            </>
                        )}

                        <hr />

                        <TensorDetailsList
                            operationDetails={details}
                            plotZoomRangeStart={zoomRangeStart}
                            plotZoomRangeEnd={zoomRangeEnd}
                            zoomedInViewMainMemory={zoomedInViewMainMemory}
                            onTensorClick={focusBufferFromClick}
                        />

                        {details.device_operations && (
                            <>
                                <h3>Device operations</h3>
                                {details.device_operations.length > 0 && (
                                    <Button
                                        icon={IconNames.Graph}
                                        intent={Intent.PRIMARY}
                                        loading={isDeviceOperationsGraphLoading}
                                        onClick={() => setDeviceOperationsGraphOpen(true)}
                                        onMouseEnter={prefetchDeviceOperationsGraph}
                                        onFocus={prefetchDeviceOperationsGraph}
                                    >
                                        Device operations graph view
                                    </Button>
                                )}
                                <DeviceOperationsFullRender
                                    deviceOperations={details.device_operations}
                                    details={details}
                                    onLegendClick={focusBufferFromClick}
                                    hasRecordedError={!!operationDetails?.error}
                                />
                            </>
                        )}

                        {operation?.arguments && (
                            <div className='arguments-wrapper'>
                                <OperationArguments operation={operation} />
                            </div>
                        )}
                    </>
                ) : (
                    <p className='not-found-message'>Operation {operationId} not found</p>
                )}
                {deviceOperationsGraphOpen && details.device_operations && details.device_operations.length > 0 && (
                    // Its own boundary: without one, the dialog's load would suspend up to Layout and
                    // swap this whole page for the route fallback. The button shows it is loading until it arrives.
                    <Suspense fallback={<GraphLoadingSignal onLoadingChange={setIsDeviceOperationsGraphLoading} />}>
                        <GraphComponent
                            data={details.device_operations}
                            open={deviceOperationsGraphOpen}
                            onClose={() => setDeviceOperationsGraphOpen(false)}
                        />
                    </Suspense>
                )}
            </div>
        </>
    );
};

export default OperationDetailsComponent;
