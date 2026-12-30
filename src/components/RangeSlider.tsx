// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Button, InputGroup, Intent, NumberRange, RangeSlider, Size, Tooltip } from '@blueprintjs/core';
import { useAtom, useAtomValue, useSetAtom } from 'jotai';
import { IconNames } from '@blueprintjs/icons';
import { useLocation } from 'react-router';
import { useCallback, useEffect, useId, useMemo, useState } from 'react';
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
import {
    clampToRange,
    indexOpPerfLinks,
    mapOperationRangeToPerf,
    mapPerfRangeToOperation,
} from '../functions/perfRangeSelection';
import { PERFORMANCE_LOAD_FAILED } from '../definitions/Performance';
import useTransitionalRange from '../hooks/useTransitionalRange';
import indexFirstById from '../functions/indexFirstById';
import { getClampedNote, getKeptNote, getNotWholeNumberNote } from '../definitions/RangeValueNote';

const RANGE_STEP = 25;
const WHOLE_NUMBER = /^-?\d+$/;

// Each value indexes the handle's end of a NumberRange
enum RangeHandle {
    MIN = 0,
    MAX = 1,
}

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
    // Ranges are not applied to comparisons, so Performance.tsx holds the range at the full track while one is shown
    const shouldDisablePerfRange = !isPerformanceRoute || !!comparisonReportList;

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

    // A typed value applies on blur or Enter, so it commits urgently rather than through the slider's transition
    const handlePerformanceValueCommit = (text: string, handle: RangeHandle) => {
        const typedRange = selectedPerformanceRange && getTypedRange(text, handle, selectedPerformanceRange, perfRange);

        if (typedRange) {
            performanceSlider.cancel();
            commitPerformanceRange(typedRange);
        }
    };

    const handleOperationValueCommit = (text: string, handle: RangeHandle) => {
        const typedRange =
            selectedOperationRange && getTypedRange(text, handle, selectedOperationRange, operationRange);

        if (typedRange) {
            operationSlider.cancel();
            commitOperationRange(typedRange);
        }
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
                            <RangeValueInput
                                value={shownPerformanceRange![0]}
                                track={perfRange}
                                handle={RangeHandle.MIN}
                                onCommit={handlePerformanceValueCommit}
                                disabled={shouldDisablePerfRange}
                                label='Performance min value'
                            />
                            <RangeValueInput
                                value={shownPerformanceRange![1]}
                                track={perfRange}
                                handle={RangeHandle.MAX}
                                onCommit={handlePerformanceValueCommit}
                                disabled={shouldDisablePerfRange}
                                label='Performance max value'
                            />
                        </div>
                    </div>

                    {/* The panel mounts collapsed, so each slider remounts once it can measure its track */}
                    {perfRange && selectedPerformanceRange && (
                        <RemountOnResize
                            className='slider-container'
                            onBlur={performanceSlider.onRelease}
                        >
                            {isSingleIdTrack(perfRange) ? (
                                <SingleIdLabel
                                    label={renderPerformanceLabel(perfRange[0], { isHandleTooltip: true })}
                                />
                            ) : (
                                <RangeSlider
                                    value={shownPerformanceRange!}
                                    onChange={performanceSlider.onChange}
                                    onRelease={performanceSlider.onRelease}
                                    min={perfRange[0]}
                                    max={perfRange[1]}
                                    labelStepSize={getStepSize(perfRange[1])}
                                    disabled={shouldDisablePerfRange}
                                    labelRenderer={renderPerformanceLabel}
                                    handleHtmlProps={{
                                        start: { 'aria-label': 'Performance min range handle' },
                                        end: { 'aria-label': 'Performance max range handle' },
                                    }}
                                />
                            )}
                            <p>Performance</p>
                        </RemountOnResize>
                    )}

                    <div className='inputs'>
                        {perfRange && (
                            <Tooltip content='Reset range'>
                                <Button
                                    icon={IconNames.RESET}
                                    onClick={() => resetPerformanceSlider(perfRange)}
                                    disabled={shouldDisablePerfRange}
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
                            <RangeValueInput
                                value={shownOperationRange![0]}
                                track={operationRange}
                                handle={RangeHandle.MIN}
                                onCommit={handleOperationValueCommit}
                                disabled={shouldDisableOpRange}
                                label='Operation min value'
                            />
                            <RangeValueInput
                                value={shownOperationRange![1]}
                                track={operationRange}
                                handle={RangeHandle.MAX}
                                onCommit={handleOperationValueCommit}
                                disabled={shouldDisableOpRange}
                                label='Operation max value'
                            />
                        </div>
                    </div>
                )}

                {operationRange && selectedOperationRange && (
                    <RemountOnResize
                        className='slider-container'
                        onBlur={operationSlider.onRelease}
                    >
                        {isSingleIdTrack(operationRange) ? (
                            <SingleIdLabel label={renderOperationLabel(operationRange[0], { isHandleTooltip: true })} />
                        ) : (
                            <RangeSlider
                                value={shownOperationRange!}
                                onChange={operationSlider.onChange}
                                onRelease={operationSlider.onRelease}
                                min={operationRange[0]}
                                max={operationRange[1]}
                                labelStepSize={getStepSize(operationRange[1])}
                                disabled={shouldDisableOpRange}
                                labelRenderer={renderOperationLabel}
                                handleHtmlProps={{
                                    start: { 'aria-label': 'Operation min range handle' },
                                    end: { 'aria-label': 'Operation max range handle' },
                                }}
                            />
                        )}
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

const isSameRange = (a: NumberRange, b: NumberRange): boolean => a[0] === b[0] && a[1] === b[1];

// Blueprint's slider divides by max - min, so a track of one id gets a label in the slider's place
const isSingleIdTrack = (track: NumberRange): boolean => track[0] === track[1];

// A track's views re-derive on a new range object, so an unchanged range keeps the old one
const keepIfUnchanged = (current: NumberRange, next: NumberRange): NumberRange =>
    isSameRange(current, next) ? current : next;

const getStepSize = (max: number) => (RANGE_STEP > max ? 1 : Math.ceil(max / RANGE_STEP));

// A cleared value stands for the handle's end of the track, so it has none while there is no track, as when the
// view report reloads or a selection outlives its report. Nor does a number too large to hold exactly, which
// could commit rounded or as Infinity with no track to clamp it. Text that is not a whole number never has one.
const getTypedValue = (text: string, handle: RangeHandle, track: NumberRange | null): number | null => {
    const typed = text.trim();

    if (typed === '') {
        return track?.[handle] ?? null;
    }

    if (!WHOLE_NUMBER.test(typed)) {
        return null;
    }

    const value = Number(typed);

    return track || Number.isSafeInteger(value) ? value : null;
};

// The selection with a typed handle kept inside the track, or null to leave the selection as it is. Unlike a dragged
// handle, a typed one that passes the other handle pushes it along, so a window can be typed in either order.
const getTypedRange = (
    text: string,
    handle: RangeHandle,
    selected: NumberRange,
    track: NumberRange | null,
): NumberRange | null => {
    const value = getTypedValue(text, handle, track);

    if (value === null) {
        return null;
    }

    const [min, max] = selected;
    const clamped = clampToRange(value, track?.[RangeHandle.MIN] ?? -Infinity, track?.[RangeHandle.MAX] ?? Infinity);
    const typedRange: NumberRange =
        handle === RangeHandle.MIN ? [clamped, Math.max(max, clamped)] : [Math.min(min, clamped), clamped];

    return isSameRange(typedRange, selected) ? null : typedRange;
};

interface DraftText {
    text: string;
    // The track it was typed against: once that reloads, the input drops the draft and shows the new selection
    track: NumberRange | null;
}

// Says why a value committed with Enter is not what was typed, or null when it is. A cleared value standing for
// its end of the track is what was typed.
const getCommitNote = (text: string, typedValue: number | null, committedValue: number): string | null => {
    if (typedValue === committedValue) {
        return null;
    }

    if (typedValue !== null) {
        return getClampedNote(committedValue);
    }

    const typed = text.trim();

    return typed === '' || WHOLE_NUMBER.test(typed)
        ? getKeptNote(committedValue)
        : getNotWholeNumberNote(committedValue);
};

interface EnteredText extends DraftText {
    // The value the text committed, taken from the first render after Enter
    committed?: number;
}

interface RangeValueInputProps {
    value: number;
    track: NumberRange | null;
    // Which end of the selection the input sets, and so which end of the track a cleared value stands for
    handle: RangeHandle;
    onCommit: (text: string, handle: RangeHandle) => void;
    disabled: boolean;
    label: string;
}

// Holds what is typed as a draft and commits it on blur or Enter, so a window can be typed in either order
// and a linked track sees no in-between keystrokes, such as the 1 of a 15. After Enter, while the input keeps
// focus, a note says why the value shown is not what was typed. It ends on the next keystroke or blur, when the
// value moves on, as under a drag, when the track reloads, or when the route disables the input.
function RangeValueInput({ value, track, handle, onCommit, disabled, label }: RangeValueInputProps) {
    const [draft, setDraft] = useState<DraftText | null>(null);
    // The text last committed with Enter, which the note compares with the value it committed
    const [entered, setEntered] = useState<EnteredText | null>(null);
    const noteId = useId();

    // A draft is dropped, not committed, when its value was never confirmed: an input disabled while it has focus,
    // as when the route changes, gets no blur event, and a draft typed against a track that has since reloaded must
    // not apply to the new one, even if the old track object comes back from the cache. A note goes with them.
    if (draft && (disabled || draft.track !== track)) {
        setDraft(null);
    }

    // The commit and the first render after it come from the same Enter, so that render's `value` is what the
    // entered text committed. The note keeps to it: a value that moves on afterwards, as under a drag, ends it.
    if (entered && (disabled || entered.track !== track || (entered.committed ?? value) !== value)) {
        setEntered(null);
    } else if (entered && entered.committed === undefined) {
        setEntered({ ...entered, committed: value });
    }

    const note = entered && getCommitNote(entered.text, getTypedValue(entered.text, handle, track), value);

    const handleDraftCommit = () => {
        if (draft) {
            onCommit(draft.text, handle);
        }

        setDraft(null);
    };

    return (
        <>
            <Tooltip
                content={note ?? undefined}
                isOpen={!!note}
                placement='top'
            >
                <InputGroup
                    value={draft ? draft.text : value.toString()}
                    onValueChange={(text) => {
                        setDraft({ text, track });
                        setEntered(null);
                    }}
                    onBlur={(event) => {
                        // The input still holds focus when the window loses it, so the draft waits for the real blur
                        if (document.activeElement !== event.currentTarget) {
                            handleDraftCommit();
                            setEntered(null);
                        }
                    }}
                    onKeyDown={(event) => {
                        if (event.key === 'Enter' && draft) {
                            setEntered(draft);
                            handleDraftCommit();
                        }
                    }}
                    className='range-value-input'
                    fill={false}
                    disabled={disabled}
                    intent={note ? Intent.WARNING : Intent.NONE}
                    size={Size.SMALL}
                    aria-label={label}
                    aria-describedby={noteId}
                />
            </Tooltip>
            {/* Mounted throughout, so a note appearing after Enter is announced; the tooltip is the visual copy */}
            <span
                id={noteId}
                className='range-value-note'
                role='status'
            >
                {note}
            </span>
        </>
    );
}

interface SingleIdLabelProps {
    label: string;
}

// A long name is cut short where the footer is narrow, so the title holds all of it
const SingleIdLabel = ({ label }: SingleIdLabelProps) => (
    <div className='single-id'>
        <span
            className='single-id-text'
            title={label}
        >
            {label}
        </span>
    </div>
);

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
