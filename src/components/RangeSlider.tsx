// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Button, InputGroup, NumberRange, RangeSlider, Size, Tooltip } from '@blueprintjs/core';
import { useAtom, useAtomValue, useSetAtom } from 'jotai';
import { IconNames } from '@blueprintjs/icons';
import { useLocation } from 'react-router';
import { useCallback, useEffect, useMemo } from 'react';
import {
    activePerformanceReportAtom,
    activePerformanceReportFolderNameAtom,
    activeProfilerReportAtom,
    comparisonPerformanceReportListAtom,
    filterBySignpostAtom,
    operationRangeAtom,
    performanceRangeAtom,
    selectedOperationRangeAtom,
    selectedPerformanceRangeAtom,
} from '../store/app';
import ROUTES from '../definitions/Routes';
import 'styles/components/RangeSlider.scss';
import RemountOnResize from './RemountOnResize';
import {
    useGetClusterDescription,
    useGetDeviceOperationListPerf,
    useOpToPerfIdFiltered,
    useOperationListRange,
    useOperationSummaries,
    usePerformanceRange,
    usePerformanceReport,
} from '../hooks/useAPI';
import { OperationSummary } from '../model/APIData';
import { PerfTableRow } from '../model/PerfTable';
import LoadingSpinner from './LoadingSpinner';
import createToastNotification from '../functions/createToastNotification';
import { ToastType } from '../definitions/ToastType';
import getResponseError from '../functions/getResponseError';
import { isRefusedSignpostRange } from '../functions/getErrorStatus';
import { indexOpPerfLinks, mapOperationRangeToPerf, mapPerfRangeToOperation } from '../functions/perfRangeSelection';
import { PERFORMANCE_LOAD_FAILED } from '../definitions/Performance';
import useTransitionalRange from '../hooks/useTransitionalRange';
import indexFirstById from '../functions/indexFirstById';

const RANGE_STEP = 25;

function Range() {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const [activePerformanceReport, setActivePerformanceReport] = useAtom(activePerformanceReportAtom);
    const activeReportFolderName = useAtomValue(activePerformanceReportFolderNameAtom);
    const setOperationRange = useSetAtom(operationRangeAtom);
    const [selectedOperationRange, setSelectedOperationRange] = useAtom(selectedOperationRangeAtom);
    const setPerformanceRange = useSetAtom(performanceRangeAtom);
    const [selectedPerformanceRange, setSelectedPerformanceRange] = useAtom(selectedPerformanceRangeAtom);
    const comparisonReportList = useAtomValue(comparisonPerformanceReportListAtom);
    const [signpostRange, setSignpostRange] = useAtom(filterBySignpostAtom);
    const hasSignpostRange = signpostRange.some((signpost) => signpost !== null);

    const { data: operations } = useOperationSummaries();
    const { data: perfData, error: perfDataError } = usePerformanceReport(activeReportFolderName);
    const { error: clusterError } = useGetClusterDescription();
    const location = useLocation();
    const listPerf = useGetDeviceOperationListPerf();
    const isInSync = listPerf?.length > 0;
    const opIdsMap = useOpToPerfIdFiltered();
    const operationRange = useOperationListRange();
    const perfRange = usePerformanceRange();

    const opMin = operationRange?.[0];
    const opMax = operationRange?.[1];
    const perfMin = perfRange?.[0];
    const perfMax = perfRange?.[1];

    // Lookups for the linked-range mapping, which runs on every committed drag step
    const opPerfLinkIndex = useMemo(() => (isInSync ? indexOpPerfLinks(opIdsMap) : null), [isInSync, opIdsMap]);

    // A user change to one track carries onto the other in the same update, so a linked drag step
    // renders once: inside the slider's transition while dragging, urgently for a typed value.
    // Resets and writes from outside the slider set each atom on its own and carry nothing over.
    const commitPerformanceRange = useCallback(
        (value: NumberRange) => {
            setSelectedPerformanceRange(value);

            // Only while the view report has loaded: a perf track that is reloading is about to be
            // reset to its new range, and nothing would reset an operation range moved meanwhile
            if (opPerfLinkIndex && operationRange && perfRange) {
                setSelectedOperationRange((current) =>
                    current
                        ? keepIfUnchanged(
                              current,
                              mapPerfRangeToOperation(value, opPerfLinkIndex, operationRange, current),
                          )
                        : current,
                );
            }
        },
        [setSelectedPerformanceRange, setSelectedOperationRange, opPerfLinkIndex, operationRange, perfRange],
    );
    const commitOperationRange = useCallback(
        (value: NumberRange) => {
            setSelectedOperationRange(value);

            if (opPerfLinkIndex && perfRange) {
                setSelectedPerformanceRange((current) =>
                    current
                        ? keepIfUnchanged(current, mapOperationRangeToPerf(value, opPerfLinkIndex, perfRange, current))
                        : current,
                );
            }
        },
        [setSelectedOperationRange, setSelectedPerformanceRange, opPerfLinkIndex, perfRange],
    );
    const performanceSlider = useTransitionalRange(selectedPerformanceRange, commitPerformanceRange, perfRange);
    const operationSlider = useTransitionalRange(selectedOperationRange, commitOperationRange, operationRange);

    const shownPerformanceRange = performanceSlider.value ?? selectedPerformanceRange;
    const shownOperationRange = operationSlider.value ?? selectedOperationRange;

    const operationById = useMemo(() => indexFirstById(operations, (operation) => operation.id), [operations]);
    const perfRowById = useMemo(() => indexFirstById(perfData?.report, (row) => parseInt(row.id, 10)), [perfData]);
    const renderOperationLabel = useCallback(
        (id: number, options?: { isHandleTooltip: boolean }) =>
            getOperationLabel(id, operationById, options?.isHandleTooltip),
        [operationById],
    );
    const renderPerformanceLabel = useCallback(
        (id: number, options?: { isHandleTooltip: boolean }) =>
            getPerformanceLabel(id, perfRowById, options?.isHandleTooltip),
        [perfRowById],
    );

    const isOperationDetails = location.pathname.includes(`${ROUTES.OPERATIONS}/`);
    const isPerformanceRoute = location.pathname === ROUTES.PERFORMANCE;
    const shouldDisableOpRange = isOperationDetails || isPerformanceRoute;

    const resetSliders = () => {
        performanceSlider.cancel();
        operationSlider.cancel();
        setSelectedOperationRange(operationRange);
        setSelectedPerformanceRange(perfRange);
    };

    const resetPerformanceSlider = (range: NumberRange) => {
        if (isInSync) {
            resetSliders();
        } else {
            performanceSlider.cancel();
            setSelectedPerformanceRange(range);
        }
    };

    const resetOperationSlider = (range: NumberRange) => {
        if (isInSync) {
            resetSliders();
        } else {
            operationSlider.cancel();
            setSelectedOperationRange(range);
        }
    };

    // Typed values apply at once, so they commit urgently rather than through the slider's transition
    const typePerformanceRange = (value: NumberRange) => {
        performanceSlider.cancel();
        commitPerformanceRange(value);
    };

    const typeOperationRange = (value: NumberRange) => {
        operationSlider.cancel();
        commitOperationRange(value);
    };

    useEffect(() => {
        if (operationRange) {
            setOperationRange(operationRange);
            setSelectedOperationRange(operationRange);
        }
    }, [operationRange, setOperationRange, setSelectedOperationRange]);

    useEffect(() => {
        if (perfRange) {
            setPerformanceRange(perfRange);
            setSelectedPerformanceRange(perfRange);
        }
    }, [perfRange, setPerformanceRange, setSelectedPerformanceRange]);

    useEffect(() => {
        if (!perfDataError || !activePerformanceReport) {
            return;
        }

        // The API refuses a signpost range the report cannot honour. That is a fault in
        // the view, not the report: unloading the report would leave the range keyed to
        // it, so opening it again would be refused again. Drop the range and keep it.
        if (isRefusedSignpostRange(perfDataError, hasSignpostRange)) {
            const message = `Signpost range removed: ${getResponseError(perfDataError, PERFORMANCE_LOAD_FAILED)}`;

            createToastNotification(message, activePerformanceReport.reportName, ToastType.WARNING);
            setSignpostRange([null, null]);
            return;
        }

        const message = `Error loading report: ${getResponseError(perfDataError, PERFORMANCE_LOAD_FAILED)}`;

        createToastNotification(message, activePerformanceReport.reportName, ToastType.ERROR);
        setActivePerformanceReport(null);
    }, [perfDataError, activePerformanceReport, setActivePerformanceReport, hasSignpostRange, setSignpostRange]);

    useEffect(() => {
        if (clusterError && activeProfilerReport) {
            createToastNotification(
                'Cluster description not found, Topology unavailable',
                activeProfilerReport?.reportName,
                ToastType.WARNING,
            );
        }
    }, [clusterError, activeProfilerReport]);

    return selectedOperationRange || selectedPerformanceRange ? (
        <div className='range-slider'>
            {selectedPerformanceRange && (
                <div className='slider'>
                    <div className='inputs'>
                        <div className='group'>
                            <InputGroup
                                value={shownPerformanceRange![0].toString()}
                                onValueChange={(value) =>
                                    typePerformanceRange([
                                        // `perfRange` is null while the view report reloads: keep the current handle
                                        parseInt(value, 10) || perfMin || selectedPerformanceRange[0],
                                        selectedPerformanceRange[1],
                                    ])
                                }
                                fill={false}
                                disabled={!isPerformanceRoute}
                                size={Size.SMALL}
                                aria-label='Performance min value'
                            />
                            <InputGroup
                                value={shownPerformanceRange![1].toString()}
                                onValueChange={(value) =>
                                    typePerformanceRange([
                                        selectedPerformanceRange[0],
                                        parseInt(value, 10) || perfMax || selectedPerformanceRange[1],
                                    ])
                                }
                                fill={false}
                                disabled={!isPerformanceRoute}
                                size={Size.SMALL}
                                aria-label='Performance max value'
                            />
                        </div>
                    </div>

                    {/* The panel mounts collapsed, so each slider remounts once it can measure its track */}
                    {perfMin && perfMax && selectedPerformanceRange && (
                        <RemountOnResize
                            className='slider-container'
                            onBlur={performanceSlider.onRelease}
                        >
                            <RangeSlider
                                value={shownPerformanceRange!}
                                onChange={performanceSlider.onChange}
                                onRelease={performanceSlider.onRelease}
                                min={perfMin}
                                max={perfMax}
                                labelStepSize={getStepSize(perfMax)}
                                disabled={!isPerformanceRoute || !!comparisonReportList}
                                labelRenderer={renderPerformanceLabel}
                                handleHtmlProps={{
                                    start: { 'aria-label': 'Performance min range handle' },
                                    end: { 'aria-label': 'Performance max range handle' },
                                }}
                            />
                            <p>Performance</p>
                        </RemountOnResize>
                    )}

                    <div className='inputs'>
                        {perfRange && (
                            <Tooltip content='Reset range'>
                                <Button
                                    icon={IconNames.RESET}
                                    onClick={() => resetPerformanceSlider(perfRange)}
                                    disabled={!isPerformanceRoute}
                                    size={Size.SMALL}
                                    aria-label='Reset performance range'
                                />
                            </Tooltip>
                        )}
                    </div>
                </div>
            )}

            <div className='slider'>
                {selectedOperationRange && (
                    <div className='inputs'>
                        <div className='group'>
                            <InputGroup
                                value={shownOperationRange![0].toString()}
                                onValueChange={(value) =>
                                    typeOperationRange([
                                        // `operationRange` can be null while a selection from the
                                        // previous report is still in the atom, so fall back to the
                                        // current handle rather than writing `undefined` into it.
                                        parseInt(value, 10) || opMin || selectedOperationRange[0],
                                        selectedOperationRange[1],
                                    ])
                                }
                                fill={false}
                                disabled={shouldDisableOpRange}
                                size={Size.SMALL}
                                aria-label='Operation min value'
                            />
                            <InputGroup
                                value={shownOperationRange![1].toString()}
                                onValueChange={(value) =>
                                    typeOperationRange([
                                        selectedOperationRange[0],
                                        parseInt(value, 10) || opMax || selectedOperationRange[1],
                                    ])
                                }
                                fill={false}
                                disabled={shouldDisableOpRange}
                                size={Size.SMALL}
                                aria-label='Operation max value'
                            />
                        </div>
                    </div>
                )}

                {opMin && opMax && selectedOperationRange && (
                    <RemountOnResize
                        className='slider-container'
                        onBlur={operationSlider.onRelease}
                    >
                        <RangeSlider
                            value={shownOperationRange!}
                            onChange={operationSlider.onChange}
                            onRelease={operationSlider.onRelease}
                            min={opMin}
                            max={opMax}
                            labelStepSize={getStepSize(opMax)}
                            disabled={shouldDisableOpRange}
                            labelRenderer={renderOperationLabel}
                            handleHtmlProps={{
                                start: { 'aria-label': 'Operation min range handle' },
                                end: { 'aria-label': 'Operation max range handle' },
                            }}
                        />
                        <p>Operations</p>
                    </RemountOnResize>
                )}

                {operationRange && (
                    <Tooltip content='Reset range'>
                        <Button
                            icon={IconNames.RESET}
                            onClick={() => resetOperationSlider(operationRange)}
                            disabled={shouldDisableOpRange}
                            size={Size.SMALL}
                            aria-label='Reset operation range'
                        />
                    </Tooltip>
                )}
            </div>
        </div>
    ) : (
        <LoadingSpinner />
    );
}

// The linked track's views re-derive on a new range object, so an unchanged mapping keeps the old one
const keepIfUnchanged = (current: NumberRange, next: NumberRange): NumberRange =>
    current[0] === next[0] && current[1] === next[1] ? current : next;

const getStepSize = (max: number) => (RANGE_STEP > max ? 1 : Math.ceil(max / RANGE_STEP));

const getOperationLabel = (
    selectedId: number,
    operationById: Map<number, Pick<OperationSummary, 'id' | 'name'>>,
    isTooltip?: boolean,
): string => {
    const matchingOperation = operationById.get(selectedId);

    return matchingOperation && isTooltip
        ? `${matchingOperation.id}\xA0${matchingOperation.name}`
        : selectedId.toString();
};

const getPerformanceLabel = (selectedId: number, rowById: Map<number, PerfTableRow>, isTooltip?: boolean): string => {
    const matchingRow = rowById.get(selectedId);

    return matchingRow && isTooltip ? `${matchingRow.id}\xA0${matchingRow.raw_op_code}` : selectedId.toString();
};

export default Range;
