// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Button, ButtonGroup, ButtonVariant, Intent, PopoverPosition, Size, Tooltip } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { useVirtualizer } from '@tanstack/react-virtual';
import classNames from 'classnames';
import { useAtom, useAtomValue } from 'jotai';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router';
import 'styles/components/ListView.scss';
import ROUTES from '../definitions/Routes';
import { ScrollLocations } from '../definitions/VirtualLists';
import { SortingOptions } from '../definitions/SortingOptions';
import { StackTraceLanguage } from '../definitions/StackTrace';
import getResponseError from '../functions/getResponseError';
import { formatSize } from '../functions/math';
import { formatOperationIdLabel } from '../functions/formatting';
import {
    useAllocationFailureDetails,
    useGetUniqueDeviceOperationsList,
    useOperationRecords,
    useOperationSummaries,
} from '../hooks/useAPI';
import { useLinkedReportDeviceTimeTotalUs } from '../hooks/useDeviceOperationPerf';
import useRestoreScrollPosition from '../hooks/useRestoreScrollPosition';
import useScrollShade from '../hooks/useScrollShade';
import { OperationRecord } from '../model/APIData';
import {
    operationListFilterAtom,
    selectedDeviceOperationsAtom,
    selectedOperationRangeAtom,
    shouldCollapseAllOperationsAtom,
    shouldSortByIDAtom,
    shouldSortDurationAtom,
    showOperationErrorsOnlyAtom,
} from '../store/app';
import Collapsible from './Collapsible';
import ListItem from './ListItem';
import LoadingSpinner from './LoadingSpinner';
import SourceFileButton from './operation-details/SourceFileButton';
import { summarySourceData } from '../functions/stackTraceSource';
import OperationArguments from './OperationArguments';
import OperationListPerfData from './OperationListPerfData';
import OperationPerfRowBar from './OperationPerfRowBar';
import SearchField from './SearchField';
import SimpleMultiselect from './SimpleMultiselect';
import RecordedErrorDetails from './RecordedErrorDetails';
import UnattachedErrorsCallout from './UnattachedErrorsCallout';
import { useOpPerfRowScores } from '../hooks/useOpPerfRowScores';
import { filterByOperationRange } from '../functions/filterByOperationRange';
import { ALLOCATION_FAILURE_KIND_LABELS } from '../definitions/AllocationFailure';
import { TEST_IDS } from '../definitions/TestIds';
import { AllocationFailure, AllocationFailureDetail } from '../model/AllocationFailure';
import useRecordFilterUsed from '../hooks/useRecordFilterUsed';
import { FilterSurface } from '../definitions/EventLogEvent';

const PLACEHOLDER_ARRAY_SIZE = 50;
const NO_DEVICE_OPERATION_NAMES: string[] = [];
const OPERATION_EL_HEIGHT = 39; // Height in px of each list item
const TOTAL_SHADE_HEIGHT = 100; // Total height in px of 'scroll-shade' pseudo elements

const OperationList = () => {
    'use no memo';

    const [shouldCollapseAll, setShouldCollapseAll] = useAtom(shouldCollapseAllOperationsAtom);
    const selectedOperationRange = useAtomValue(selectedOperationRangeAtom);

    const [filterQuery, setFilterQuery] = useAtom(operationListFilterAtom);
    const recordListFilterUsed = useRecordFilterUsed(FilterSurface.OPERATIONS);
    const [shouldSortByID, setShouldSortByID] = useAtom(shouldSortByIDAtom);
    const [shouldSortDuration, setShouldSortDuration] = useAtom(shouldSortDurationAtom);
    const [focusedRow, setFocusedRow] = useState<number | null>(null);
    const [expandedItems, setExpandedItems] = useState<number[]>([]);
    const [selectedDeviceOperations, setSelectedDeviceOperations] = useAtom(selectedDeviceOperationsAtom);
    const [showErrorsOnly, setShowErrorsOnly] = useAtom(showOperationErrorsOnlyAtom);

    const location = useLocation();
    const navigate = useNavigate();
    const { data: fetchedOperations, error, isLoading } = useOperationRecords();
    const { data: operationSummaries } = useOperationSummaries();
    // Every allocation failure the report records, parsed on the server so no graph is downloaded.
    const { data: allocationFailureDetails } = useAllocationFailureDetails(true);
    const { scoreByOpId, isAvailable: hasPerfRowBars } = useOpPerfRowScores();
    // Read here rather than in each virtualised row, where it would add a query observer per row.
    const totalDeviceTimeUs = useLinkedReportDeviceTimeTotalUs();
    const { hasScrolledFromTop, hasScrolledToBottom, updateScrollShade, resetScrollShade, shadeClasses } =
        useScrollShade();
    const { getListState, updateListState } = useRestoreScrollPosition(ScrollLocations.OPERATION_LIST);
    const scrollElementRef = useRef<HTMLDivElement>(null);

    const operationsWithRange = useMemo(() => {
        if (fetchedOperations && selectedOperationRange) {
            return filterByOperationRange(fetchedOperations, selectedOperationRange);
        }

        return fetchedOperations;
    }, [fetchedOperations, selectedOperationRange]);
    const uniqueDeviceOperationNames = useGetUniqueDeviceOperationsList();

    // Keyed once per report rather than looked up per rendered row: the virtual list re-renders on scroll.
    const allocationFailureByOpId = useMemo(
        () =>
            new Map<number, AllocationFailureDetail>(
                allocationFailureDetails?.map((detail) => [detail.failure.operationId, detail]),
            ),
        [allocationFailureDetails],
    );
    // The summaries carry each operation's device operation names, which the records leave out with the graph.
    const deviceOperationNamesById = useMemo(
        () =>
            new Map<number, string[]>(
                operationSummaries?.map((summary) => [summary.id, summary.device_operation_names]),
            ),
        [operationSummaries],
    );
    const hasOperationErrors = useMemo(
        () => !!fetchedOperations?.some((operation) => operation.error),
        [fetchedOperations],
    );

    const filterDeviceOperations = (list: string[]) => {
        setSelectedDeviceOperations(new Set(list));
    };

    const filteredOperationsList = useMemo(() => {
        if (operationsWithRange) {
            let operations = [...operationsWithRange];

            if (filterQuery) {
                operations = operationsWithRange?.filter((operation) =>
                    getOperationFilterName(operation).toLowerCase().includes(filterQuery.toLowerCase()),
                );
            }

            if (selectedDeviceOperations.size > 0) {
                operations = operations.filter((operation) =>
                    (deviceOperationNamesById.get(operation.id) ?? NO_DEVICE_OPERATION_NAMES).some((opName) =>
                        selectedDeviceOperations.has(opName),
                    ),
                );
            }

            if (showErrorsOnly) {
                operations = operations.filter((operation) => operation.error);
            }

            if (isSortingModeActive(shouldSortByID)) {
                operations = operations.sort((a, b) => a.id - b.id);

                if (shouldSortByID === SortingOptions.DESCENDING) {
                    operations = operations.reverse();
                }
            } else if (isSortingModeActive(shouldSortDuration)) {
                operations = operations.sort((a, b) => a.duration - b.duration);

                if (shouldSortDuration === SortingOptions.DESCENDING) {
                    operations = operations.reverse();
                }
            }

            return operations;
        }

        return [];
    }, [
        //
        operationsWithRange,
        filterQuery,
        selectedDeviceOperations,
        deviceOperationNamesById,
        showErrorsOnly,
        shouldSortByID,
        shouldSortDuration,
    ]);

    const {
        scrollOffset: restoredOffset,
        measurementsCache: restoredMeasurementsCache,
        expandedItems: restoredExpandedItems,
    } = useMemo(() => getListState(), [getListState]) ?? {};

    // eslint-disable-next-line react-hooks/incompatible-library
    const virtualizer = useVirtualizer({
        estimateSize: () => OPERATION_EL_HEIGHT,
        getScrollElement: () => scrollElementRef.current,
        overscan: 10,
        initialMeasurementsCache: restoredMeasurementsCache,
        count: filteredOperationsList?.length || PLACEHOLDER_ARRAY_SIZE,
        initialOffset: restoredOffset || 0,
        // TODO: Can help prevent stuttering when scrolling back up but needs more research
        // measureElement: (element, _entry, instance) => {
        //     const direction = instance.scrollDirection;
        //     if (direction === 'forward' || direction === null) {
        //         // Allow remeasuring when scrolling down or direction is null
        //         return element.getBoundingClientRect().height;
        //     }
        //     // When scrolling up, use cached measurement to prevent stuttering
        //     const indexKey = Number(element.getAttribute('data-index'));
        //     const cachedMeasurement = instance.measurementsCache[indexKey]?.size;
        //     return cachedMeasurement || element.getBoundingClientRect().height;
        // },
    });

    const virtualItems = virtualizer.getVirtualItems();
    const virtualHeight = virtualizer.getTotalSize() - TOTAL_SHADE_HEIGHT;
    const numberOfOperations = filteredOperationsList?.length || PLACEHOLDER_ARRAY_SIZE;

    // Store latest values in refs for unmount cleanup
    const scrollOffsetRef = useRef(virtualizer.scrollOffset);
    const measurementsCacheRef = useRef(virtualizer.measurementsCache);
    const expandedItemsRef = useRef(expandedItems);

    const handleToggleCollapsible = useCallback((operationId: number) => {
        setExpandedItems((currentExpanded) => {
            const newList = currentExpanded || [];

            return newList.includes(operationId)
                ? newList.filter((id) => id !== operationId)
                : [...newList, operationId];
        });
    }, []);

    const handleSortByID = useCallback(() => {
        setShouldSortDuration(SortingOptions.OFF);
        setShouldSortByID((current) => {
            if (current === SortingOptions.OFF) {
                return SortingOptions.ASCENDING;
            }

            if (current === SortingOptions.DESCENDING) {
                return SortingOptions.OFF;
            }

            return SortingOptions.DESCENDING;
        });
    }, [setShouldSortByID, setShouldSortDuration]);

    const handleSortByDuration = useCallback(() => {
        setShouldSortByID(SortingOptions.OFF);
        setShouldSortDuration((current) => {
            if (current === SortingOptions.OFF) {
                return SortingOptions.ASCENDING;
            }

            if (current === SortingOptions.DESCENDING) {
                return SortingOptions.OFF;
            }

            return SortingOptions.DESCENDING;
        });
    }, [setShouldSortDuration, setShouldSortByID]);

    const handleExpandAllToggle = useCallback(() => {
        setShouldCollapseAll((shouldCollapse) => !shouldCollapse);

        setExpandedItems(
            !shouldCollapseAll && filteredOperationsList ? filteredOperationsList.map((operation) => operation.id) : [],
        );
    }, [filteredOperationsList, shouldCollapseAll, setShouldCollapseAll]);

    const handleUserScrolling = useCallback(() => {
        if (scrollElementRef.current) {
            updateScrollShade(scrollElementRef.current);
        }
    }, [updateScrollShade]);

    const handleToggleStackTrace = (index: number) => {
        const scrollToIndex = index - 1;
        virtualizer.scrollToIndex(scrollToIndex < 0 ? 0 : scrollToIndex);
    };

    const scrollToIndex = useCallback(
        (index: number) => virtualizer.scrollToIndex(index, { align: 'start' }),
        [virtualizer],
    );

    const scrollToTop = () => {
        setFocusedRow(null);
        scrollToIndex(0);
    };

    const scrollToEnd = () => {
        setFocusedRow(null);
        scrollToIndex(numberOfOperations);
    };

    const sortByIdControl = useMemo(() => {
        let label = 'Clear ID sorting';

        if (shouldSortByID === SortingOptions.OFF) {
            label = 'Sort by ID (ascending)';
        }
        if (shouldSortByID === SortingOptions.ASCENDING) {
            label = 'Sort by ID (descending)';
        }

        const icon =
            shouldSortByID === SortingOptions.ASCENDING || shouldSortByID === SortingOptions.OFF
                ? IconNames.SORT_ALPHABETICAL
                : IconNames.SORT_ALPHABETICAL_DESC;

        return { icon, label };
    }, [shouldSortByID]);

    const sortByDurationControl = useMemo(() => {
        let label = 'Clear Duration sorting';

        if (shouldSortDuration === SortingOptions.OFF) {
            label = 'Sort by Duration (ascending)';
        }
        if (shouldSortDuration === SortingOptions.ASCENDING) {
            label = 'Sort by Duration (descending)';
        }

        const icon =
            shouldSortDuration === SortingOptions.ASCENDING || shouldSortDuration === SortingOptions.OFF
                ? IconNames.SORT_NUMERICAL
                : IconNames.SORT_NUMERICAL_DESC;

        return { icon, label };
    }, [shouldSortDuration]);

    const shouldCollapseAllLabel = shouldCollapseAll ? 'Collapse all' : 'Expand all';
    const scrollToTopLabel = 'Scroll to top';
    const scrollToBottomLabel = 'Scroll to bottom';
    // A report can record errors no operation in the list has attached.
    const showErrorsOnlyLabel = getShowErrorsOnlyLabel(showErrorsOnly, hasOperationErrors);

    useEffect(() => {
        const initialOperationId = location.state?.previousOperationId;

        if (initialOperationId) {
            const operationIndex =
                filteredOperationsList?.findIndex(
                    (operation: OperationRecord) => operation.id === parseInt(initialOperationId, 10),
                ) || 0;

            setFocusedRow(operationIndex);

            // Navigating to the same page replaces the entry in the browser history
            void navigate(ROUTES.OPERATIONS, { replace: true });
        }
    }, [filteredOperationsList, location.state?.previousOperationId, navigate]);

    useEffect(() => {
        if (virtualHeight <= 0 && scrollElementRef.current) {
            scrollElementRef.current.scrollTop = 0;
            resetScrollShade();
        } else if (scrollElementRef.current) {
            updateScrollShade(scrollElementRef.current);
        }
    }, [virtualHeight, updateScrollShade, resetScrollShade]);

    // Restore expanded items on mount
    useEffect(() => {
        setExpandedItems(restoredExpandedItems || []);
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    // Keep stored refs updated
    useEffect(() => {
        scrollOffsetRef.current = virtualizer.scrollOffset;
    }, [virtualizer.scrollOffset]);
    useEffect(() => {
        measurementsCacheRef.current = virtualizer.measurementsCache;
    }, [virtualizer.measurementsCache]);
    useEffect(() => {
        expandedItemsRef.current = expandedItems;
    }, [expandedItems]);

    // Update stored list state on unmount
    useEffect(() => {
        return () => {
            updateListState({
                scrollOffset: scrollOffsetRef.current || 0,
                measurementsCache: measurementsCacheRef.current,
                expandedItems: expandedItemsRef.current,
            });
        };
    }, [updateListState, filteredOperationsList]);

    return (
        // TODO: Turn this into a generic ListView component used by OperationList and TensorList
        <fieldset className='list-wrap operations-list-component'>
            <legend>Operations</legend>

            <div className='list-controls'>
                <SearchField
                    placeholder='Filter operations'
                    searchQuery={filterQuery}
                    onQueryChanged={(value) => {
                        setFilterQuery(value);
                        recordListFilterUsed(value !== '');
                    }}
                />

                <SimpleMultiselect
                    label='Device Operations'
                    optionList={uniqueDeviceOperationNames || []}
                    onUpdateHandler={filterDeviceOperations}
                    initialValue={selectedDeviceOperations ? Array.from(selectedDeviceOperations) : []}
                />

                <ButtonGroup variant={ButtonVariant.MINIMAL}>
                    <Tooltip
                        content={showErrorsOnlyLabel}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() => setShowErrorsOnly(!showErrorsOnly)}
                            icon={IconNames.ERROR}
                            variant={showErrorsOnly ? ButtonVariant.OUTLINED : undefined}
                            // Stays enabled while active so it can always be switched back off.
                            disabled={!hasOperationErrors && !showErrorsOnly}
                            aria-label={showErrorsOnlyLabel}
                            aria-pressed={showErrorsOnly}
                            data-testid={TEST_IDS.OPERATION_LIST_ERRORS_ONLY}
                        />
                    </Tooltip>

                    <Tooltip
                        content={shouldCollapseAllLabel}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() => handleExpandAllToggle()}
                            endIcon={shouldCollapseAll ? IconNames.CollapseAll : IconNames.ExpandAll}
                            aria-label={shouldCollapseAllLabel}
                        />
                    </Tooltip>

                    <Tooltip
                        content={sortByIdControl.label}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() => handleSortByID()}
                            icon={sortByIdControl.icon}
                            variant={isSortingModeActive(shouldSortByID) ? ButtonVariant.OUTLINED : undefined}
                            aria-label={sortByIdControl.label}
                        />
                    </Tooltip>

                    <Tooltip
                        content={sortByDurationControl.label}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() => handleSortByDuration()}
                            icon={sortByDurationControl.icon}
                            variant={isSortingModeActive(shouldSortDuration) ? ButtonVariant.OUTLINED : undefined}
                            aria-label={sortByDurationControl.label}
                        />
                    </Tooltip>

                    <Tooltip
                        content={scrollToTopLabel}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={scrollToTop}
                            icon={IconNames.DOUBLE_CHEVRON_UP}
                            aria-label={scrollToTopLabel}
                        />
                    </Tooltip>

                    <Tooltip
                        content={scrollToBottomLabel}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={scrollToEnd}
                            icon={IconNames.DOUBLE_CHEVRON_DOWN}
                            aria-label={scrollToBottomLabel}
                        />
                    </Tooltip>
                </ButtonGroup>

                {!isLoading && (
                    <p className='result-count'>
                        {operationsWithRange && (filterQuery || selectedDeviceOperations.size > 0 || showErrorsOnly)
                            ? `Showing ${numberOfOperations} of ${operationsWithRange.length} operations`
                            : `Showing ${numberOfOperations} operations`}
                    </p>
                )}
            </div>

            <UnattachedErrorsCallout />

            <div
                ref={scrollElementRef}
                className={classNames('scrollable-element', {
                    [shadeClasses.top]: hasScrolledFromTop && virtualHeight >= 0,
                    [shadeClasses.bottom]: !hasScrolledToBottom && numberOfOperations > virtualItems.length,
                })}
                onScroll={handleUserScrolling}
            >
                <div
                    style={{
                        // Div is sized to the maximum required to render all list items minus our shade element heights
                        height: virtualHeight,
                    }}
                >
                    <ul
                        className='list-container'
                        style={{
                            // Tracks scroll position
                            transform: `translateY(${virtualItems[0]?.start ?? 0}px)`,
                        }}
                    >
                        {filteredOperationsList?.length ? (
                            virtualItems.map((virtualRow) => {
                                const operation = filteredOperationsList[virtualRow.index];
                                const operationSourceData = summarySourceData(operation);
                                const allocationFailureDetail = allocationFailureByOpId.get(operation.id);

                                return (
                                    <li
                                        className={classNames('list-item-container', {
                                            'focus-fade': focusedRow === virtualRow.index,
                                        })}
                                        key={virtualRow.key}
                                        ref={virtualizer.measureElement}
                                        data-id={operation.id}
                                        data-index={virtualRow.index}
                                    >
                                        <Collapsible
                                            collapseClassName='list-collapsible'
                                            onExpandToggle={() => handleToggleCollapsible(operation.id)}
                                            label={
                                                <Tooltip
                                                    content={getErrorTooltip(allocationFailureDetail?.failure)}
                                                    placement={PopoverPosition.TOP}
                                                    disabled={!operation?.error}
                                                >
                                                    <ListItem
                                                        filterName={getOperationFilterName(operation)}
                                                        filterQuery={filterQuery}
                                                        icon={operation?.error ? IconNames.ERROR : IconNames.CUBE}
                                                        iconColour={operation?.error ? 'error' : 'operation'}
                                                    >
                                                        {hasPerfRowBars && (
                                                            <OperationPerfRowBar
                                                                score={scoreByOpId.get(operation.id)}
                                                            />
                                                        )}
                                                    </ListItem>
                                                </Tooltip>
                                            }
                                            additionalElements={
                                                <>
                                                    <Button
                                                        className='buffer-view'
                                                        onClick={() => navigate(`${ROUTES.OPERATIONS}/${operation.id}`)}
                                                        text='Memory details'
                                                        intent={Intent.PRIMARY}
                                                        endIcon={IconNames.SEGMENTED_CONTROL}
                                                        size={Size.SMALL}
                                                    />
                                                    {operationSourceData && (
                                                        <SourceFileButton
                                                            filePath={operationSourceData.filePath}
                                                            sourceFileId={operation.stack_trace_source_file_id}
                                                            lineNumber={operationSourceData.lineNumber}
                                                            language={StackTraceLanguage.PYTHON}
                                                            size={Size.SMALL}
                                                            variant={ButtonVariant.OUTLINED}
                                                            ariaLabel={`View source for operation ${operation.id} ${operation.name}`}
                                                        />
                                                    )}
                                                </>
                                            }
                                            isOpen={!!expandedItems?.includes(operation.id)}
                                            keepChildrenMounted
                                        >
                                            <div className='arguments-wrapper'>
                                                <p className='monospace'>
                                                    Python execution time: {formatSize(operation.duration)} s
                                                </p>

                                                {operation?.error && (
                                                    <RecordedErrorDetails
                                                        className='memory-error'
                                                        error={operation.error}
                                                        allocationFailure={allocationFailureDetail}
                                                        onExpandChange={() => handleToggleStackTrace(virtualRow.index)}
                                                    />
                                                )}

                                                <OperationListPerfData
                                                    operation={operation}
                                                    deviceOperationNames={
                                                        deviceOperationNamesById.get(operation.id) ??
                                                        NO_DEVICE_OPERATION_NAMES
                                                    }
                                                    totalDeviceTimeUs={totalDeviceTimeUs}
                                                />

                                                {operation.arguments && (
                                                    <OperationArguments
                                                        operation={operation}
                                                        operationIndex={virtualRow.index}
                                                        onCollapseTensor={virtualizer.scrollToIndex}
                                                    />
                                                )}
                                            </div>
                                        </Collapsible>
                                    </li>
                                );
                            })
                        ) : (
                            <>
                                {isLoading ? <LoadingSpinner /> : <p>No results</p>}
                                {error && <div>An error occurred: {getResponseError(error)}</div>}
                            </>
                        )}
                    </ul>
                </div>
            </div>
        </fieldset>
    );
};

function getErrorTooltip(allocationFailure?: AllocationFailure) {
    return allocationFailure
        ? `${ALLOCATION_FAILURE_KIND_LABELS[allocationFailure.kind]} recorded in operation`
        : 'Error recorded in operation';
}

function getShowErrorsOnlyLabel(showErrorsOnly: boolean, hasOperationErrors: boolean) {
    if (showErrorsOnly) {
        return 'Show all operations';
    }

    return hasOperationErrors ? 'Show only operations with an error' : 'No operation in the list has an error attached';
}

function getOperationFilterName(operation: OperationRecord) {
    return `${formatOperationIdLabel(operation.id, operation.name, operation.operationFileIdentifier)} `;
}

function isSortingModeActive(sorting: SortingOptions) {
    return sorting === SortingOptions.ASCENDING || sorting === SortingOptions.DESCENDING;
}

export default OperationList;
