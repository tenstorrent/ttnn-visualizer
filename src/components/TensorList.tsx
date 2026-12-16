// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Button, ButtonGroup, ButtonVariant, Icon, Intent, PopoverPosition, Size, Tooltip } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import '@blueprintjs/select/lib/css/blueprint-select.css';
import { useVirtualizer } from '@tanstack/react-virtual';
import classNames from 'classnames';
import { useAtom, useAtomValue } from 'jotai';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { useLocation, useNavigate } from 'react-router';
import 'styles/components/ListView.scss';
import { MAX_NUM_CONSUMERS } from '../definitions/ProducersConsumers';
import ROUTES from '../definitions/Routes';
import { ScrollLocations } from '../definitions/VirtualLists';
import { SortingOptions } from '../definitions/SortingOptions';
import getResponseError from '../functions/getResponseError';
import isValidNumber from '../functions/isValidNumber';
import { formatMemorySize } from '../functions/math';
import { toReadableShape, toReadableType } from '../functions/formatting';
import { useGetTensorDeallocationReportByOperation, useOperationRecords, useTensors } from '../hooks/useAPI';
import useRestoreScrollPosition from '../hooks/useRestoreScrollPosition';
import useScrollShade from '../hooks/useScrollShade';
import { Tensor } from '../model/APIData';
import { BufferType, BufferTypeLabel } from '../model/BufferType';
import {
    selectedOperationRangeAtom,
    shouldCollapseAllTensorsAtom,
    shouldSortBySizeAtom,
    showHighConsumerTensorsAtom,
    showLateDeallocatedTensorsAtom,
    tensorBufferTypeFiltersAtom,
    tensorListFilterAtom,
} from '../store/app';
import BufferDetails from './BufferDetails';
import Collapsible from './Collapsible';
import ListItem from './ListItem';
import LoadingSpinner from './LoadingSpinner';
import MultiSelectField from './MultiSelectField';
import SearchField from './SearchField';
import useRecordFilterUsed from '../hooks/useRecordFilterUsed';
import { DrilldownTarget, FilterSurface } from '../definitions/EventLogEvent';
import { recordDrilldownOpened } from '../functions/surfaceEvents';

const PLACEHOLDER_ARRAY_SIZE = 50;
const OPERATION_EL_HEIGHT = 39; // Estimated size of each element in px
const TOTAL_SHADE_HEIGHT = 100; // Total height in px of 'scroll-shade' pseudo elements
const HIGH_CONSUMER_INTENT = Intent.DANGER;
// Host tensors, and any other whose memory config declares no buffer type.
const NO_BUFFER_TYPE_LABEL = 'No buffer type';

const TensorList = () => {
    'use no memo';

    const [shouldCollapseAll, setShouldCollapseAll] = useAtom(shouldCollapseAllTensorsAtom);
    const [bufferTypeFilters, setBufferTypeFilters] = useAtom(tensorBufferTypeFiltersAtom);
    const [showHighConsumerTensors, setShowHighConsumerTensors] = useAtom(showHighConsumerTensorsAtom);
    const [showLateDeallocatedTensors, setShowLateDeallocatedTensors] = useAtom(showLateDeallocatedTensorsAtom);
    const [shouldSortBySize, setShouldSortBySize] = useAtom(shouldSortBySizeAtom);
    const selectedOperationRange = useAtomValue(selectedOperationRangeAtom);
    const [filterQuery, setFilterQuery] = useAtom(tensorListFilterAtom);
    const recordListFilterUsed = useRecordFilterUsed(FilterSurface.TENSORS);
    const [expandedItems, setExpandedItems] = useState<number[]>([]);

    const location = useLocation();
    const navigate = useNavigate();
    const { data: operations, isLoading: isOperationsLoading } = useOperationRecords();
    const { data: fetchedTensors, error, isLoading: isTensorsLoading } = useTensors();
    const { getListState, updateListState } = useRestoreScrollPosition(ScrollLocations.TENSOR_LIST);
    const { nonDeallocatedTensorList } = useGetTensorDeallocationReportByOperation();
    const { hasScrolledFromTop, hasScrolledToBottom, updateScrollShade, resetScrollShade, shadeClasses } =
        useScrollShade();
    const scrollElementRef = useRef<HTMLDivElement>(null);

    const tensorsWithRange = useMemo(() => {
        if (fetchedTensors && selectedOperationRange) {
            return fetchedTensors.filter((tensor) => {
                // Tensors with no producers/consumers (e.g. L1_Small scratch tensors)
                // can't be range-filtered, so pass them through.
                if (tensor.producers.length === 0 && tensor.consumers.length === 0) {
                    return true;
                }

                return (
                    (tensor.producers.some((producer) => producer >= selectedOperationRange[0]) &&
                        tensor.producers.some((producer) => producer <= selectedOperationRange[1])) ||
                    (tensor.consumers.some((consumer) => consumer >= selectedOperationRange[0]) &&
                        tensor.consumers.some((consumer) => consumer <= selectedOperationRange[1]))
                );
            });
        }

        return fetchedTensors;
    }, [fetchedTensors, selectedOperationRange]);

    const filteredTensorsList = useMemo(() => {
        if (tensorsWithRange) {
            let tensors = [...tensorsWithRange];

            if (filterQuery) {
                tensors = tensorsWithRange?.filter((tensor) =>
                    getTensorFilterName(tensor).toLowerCase().includes(filterQuery.toLowerCase()),
                );
            }

            if (bufferTypeFilters && bufferTypeFilters?.length > 0) {
                tensors = tensors.filter((tensor) => bufferTypeFilters.includes(tensor.buffer_type));
            }

            if (showHighConsumerTensors) {
                tensors = tensors.filter((tensor) => tensor.consumers.length > MAX_NUM_CONSUMERS);
            }

            if (showLateDeallocatedTensors) {
                tensors = tensors.filter((tensor) => nonDeallocatedTensorList.get(tensor.id));
            }

            if (shouldSortBySize !== SortingOptions.OFF) {
                tensors.sort((a, b) => {
                    const sizeA = a.size;
                    const sizeB = b.size;

                    const isAValid = isValidNumber(sizeA);
                    const isBValid = isValidNumber(sizeB);

                    // Invalid values always go to the bottom, regardless of sort direction
                    if (!isAValid && !isBValid) {
                        return 0; // Both invalid - maintain their order
                    }
                    if (!isAValid) {
                        return 1; // a is invalid - push to bottom (a after b)
                    }
                    if (!isBValid) {
                        return -1; // b is invalid - push to bottom (a before b)
                    }

                    // Both values are valid - sort by size according to direction
                    const numA = sizeA as number;
                    const numB = sizeB as number;

                    return shouldSortBySize === SortingOptions.ASCENDING ? numA - numB : numB - numA;
                });
            }

            return tensors;
        }

        return [];
    }, [
        tensorsWithRange,
        filterQuery,
        bufferTypeFilters,
        showHighConsumerTensors,
        showLateDeallocatedTensors,
        shouldSortBySize,
        nonDeallocatedTensorList,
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
        count: filteredTensorsList?.length || PLACEHOLDER_ARRAY_SIZE,
        initialOffset: restoredOffset || 0,
    });

    const virtualItems = virtualizer.getVirtualItems();
    const virtualHeight = virtualizer.getTotalSize() - TOTAL_SHADE_HEIGHT;
    const numberOfTensors = filteredTensorsList.length || PLACEHOLDER_ARRAY_SIZE;

    // Store latest values in refs for unmount cleanup
    const scrollOffsetRef = useRef(virtualizer.scrollOffset);
    const measurementsCacheRef = useRef(virtualizer.measurementsCache);
    const expandedItemsRef = useRef(expandedItems);

    const handleUserScrolling = useCallback(() => {
        if (scrollElementRef.current) {
            updateScrollShade(scrollElementRef.current);
        }
    }, [updateScrollShade]);

    const handleToggleCollapsible = useCallback((operationId: number) => {
        setExpandedItems((currentExpanded) => {
            const newList = currentExpanded || [];
            return newList.includes(operationId)
                ? newList.filter((id) => id !== operationId)
                : [...newList, operationId];
        });
    }, []);

    const handleExpandAllToggle = useCallback(() => {
        setShouldCollapseAll((shouldCollapse) => !shouldCollapse);
        setExpandedItems(
            !shouldCollapseAll && filteredTensorsList ? filteredTensorsList.map((tensor) => tensor.id) : [],
        );
    }, [filteredTensorsList, shouldCollapseAll, setShouldCollapseAll]);

    const sortBySizeControl = useMemo(() => {
        let label = 'Clear Size sorting';

        if (shouldSortBySize === SortingOptions.OFF) {
            label = 'Sort by Size (ascending)';
        }

        if (shouldSortBySize === SortingOptions.ASCENDING) {
            label = 'Sort by Size (descending)';
        }

        const icon =
            shouldSortBySize === SortingOptions.ASCENDING || shouldSortBySize === SortingOptions.OFF
                ? IconNames.SORT_NUMERICAL
                : IconNames.SORT_NUMERICAL_DESC;

        return { label, icon };
    }, [shouldSortBySize]);

    const shouldCollapseAllLabel = shouldCollapseAll ? 'Collapse all' : 'Expand all';
    const scrollToTopLabel = 'Scroll to top';
    const scrollToBottomLabel = 'Scroll to bottom';
    const showLateDeallocatedTensorsLabel = 'Show late deallocated tensors';
    const showHighConsumerTensorsLabel = 'Show high consumer tensors';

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

    useEffect(() => {
        // Update stored list state on unmount
        return () => {
            updateListState({
                scrollOffset: scrollOffsetRef.current || 0,
                measurementsCache: measurementsCacheRef.current,
                expandedItems: expandedItemsRef.current,
            });
        };
    }, [updateListState]);

    // Restore expanded items on mount
    useEffect(() => {
        setExpandedItems(restoredExpandedItems || []);
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, []);

    useEffect(() => {
        const initialTensorId = location.state?.previousOperationId;
        if (initialTensorId && virtualizer) {
            const operationIndex =
                fetchedTensors?.findIndex((tensor: Tensor) => tensor.id === parseInt(initialTensorId, 10)) || 0;
            // Looks better if we scroll to the previous index
            virtualizer.scrollToIndex(operationIndex - 1, {
                align: 'start',
            });
            // Navigating to the same page replaces the entry in the browser history
            void navigate(ROUTES.OPERATIONS, { replace: true });
        }
    }, [virtualizer, fetchedTensors, location, navigate]);

    useEffect(() => {
        if (virtualHeight <= 0 && scrollElementRef.current) {
            scrollElementRef.current.scrollTop = 0;
            resetScrollShade();
        } else if (scrollElementRef.current) {
            updateScrollShade(scrollElementRef.current);
        }
    }, [virtualHeight, updateScrollShade, resetScrollShade]);

    return (
        // TODO: Turn this into a generic ListView component used by OperationList and TensorList
        <fieldset className='list-wrap'>
            <legend>Tensors</legend>

            <div className='list-controls'>
                <SearchField
                    placeholder='Filter tensors'
                    searchQuery={filterQuery}
                    onQueryChanged={(value) => {
                        setFilterQuery(value);
                        recordListFilterUsed(value !== '');
                    }}
                />

                <MultiSelectField<Tensor, 'buffer_type'>
                    keyName='buffer_type'
                    options={tensorsWithRange || []}
                    placeholder='Buffer type filter...'
                    values={bufferTypeFilters}
                    updateHandler={setBufferTypeFilters}
                    labelFormatter={(value) => (value === null ? NO_BUFFER_TYPE_LABEL : BufferTypeLabel[value])}
                    includeNull
                />

                <ButtonGroup variant={ButtonVariant.MINIMAL}>
                    <Tooltip
                        content={showHighConsumerTensorsLabel}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() => setShowHighConsumerTensors(!showHighConsumerTensors)}
                            endIcon={IconNames.ISSUE}
                            disabled={!tensorsWithRange?.some((tensor) => tensor.consumers.length > MAX_NUM_CONSUMERS)}
                            intent={HIGH_CONSUMER_INTENT}
                            variant={showHighConsumerTensors ? ButtonVariant.OUTLINED : undefined}
                            aria-label={showHighConsumerTensorsLabel}
                        >
                            {
                                filteredTensorsList?.filter((tensor) => tensor.consumers.length > MAX_NUM_CONSUMERS)
                                    .length
                            }
                        </Button>
                    </Tooltip>

                    <Tooltip
                        content={showLateDeallocatedTensorsLabel}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() => setShowLateDeallocatedTensors(!showLateDeallocatedTensors)}
                            endIcon={IconNames.OUTDATED}
                            intent={Intent.WARNING}
                            disabled={nonDeallocatedTensorList.size === 0}
                            variant={showLateDeallocatedTensors ? ButtonVariant.OUTLINED : undefined}
                            aria-label={showLateDeallocatedTensorsLabel}
                        >
                            {filteredTensorsList?.filter((tensor) => nonDeallocatedTensorList.get(tensor.id)).length}
                        </Button>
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
                        content={sortBySizeControl.label}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() =>
                                setShouldSortBySize((current) => {
                                    if (current === SortingOptions.OFF) {
                                        return SortingOptions.ASCENDING;
                                    }

                                    if (current === SortingOptions.DESCENDING) {
                                        return SortingOptions.OFF;
                                    }

                                    return SortingOptions.DESCENDING;
                                })
                            }
                            icon={sortBySizeControl.icon}
                            active={shouldSortBySize !== SortingOptions.OFF}
                            variant={shouldSortBySize !== SortingOptions.OFF ? ButtonVariant.OUTLINED : undefined}
                            aria-label={sortBySizeControl.label}
                        />
                    </Tooltip>

                    <Tooltip
                        content={scrollToTopLabel}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() => {
                                virtualizer.scrollToIndex(0);
                            }}
                            icon={IconNames.DOUBLE_CHEVRON_UP}
                            aria-label={scrollToTopLabel}
                        />
                    </Tooltip>

                    <Tooltip
                        content={scrollToBottomLabel}
                        placement={PopoverPosition.TOP}
                    >
                        <Button
                            onClick={() => {
                                virtualizer.scrollToIndex(numberOfTensors - 1);
                            }}
                            icon={IconNames.DOUBLE_CHEVRON_DOWN}
                            aria-label={scrollToBottomLabel}
                        />
                    </Tooltip>
                </ButtonGroup>

                {!isTensorsLoading && !isOperationsLoading ? (
                    <p className='result-count'>
                        {tensorsWithRange && (filterQuery || bufferTypeFilters)
                            ? `Showing ${numberOfTensors} of ${tensorsWithRange.length} tensors`
                            : `Showing ${numberOfTensors} tensors`}
                    </p>
                ) : null}
            </div>

            <div
                ref={scrollElementRef}
                className={classNames('scrollable-element', {
                    [shadeClasses.top]: hasScrolledFromTop && virtualHeight >= 0,
                    [shadeClasses.bottom]: !hasScrolledToBottom && numberOfTensors > virtualItems.length,
                })}
                onScroll={handleUserScrolling}
            >
                <div
                    style={{
                        // Div is sized to the maximum required to render all list items minus our shade element heights
                        height: virtualizer.getTotalSize() - TOTAL_SHADE_HEIGHT,
                    }}
                >
                    <ul
                        className='list-container'
                        style={{
                            // Tracks scroll position
                            transform: `translateY(${virtualItems[0]?.start ?? 0}px)`,
                        }}
                    >
                        {operations && filteredTensorsList?.length ? (
                            virtualItems.map((virtualRow) => {
                                const tensor = filteredTensorsList[virtualRow.index];
                                const isLateDeallocated = nonDeallocatedTensorList.get(tensor.id);

                                return (
                                    <li
                                        className='list-item-container'
                                        key={virtualRow.key}
                                        data-index={virtualRow.index}
                                        ref={virtualizer.measureElement}
                                    >
                                        <Collapsible
                                            onExpandToggle={() => handleToggleCollapsible(tensor.id)}
                                            keepChildrenMounted={false}
                                            label={
                                                <ListItem
                                                    filterName={getTensorFilterName(tensor)}
                                                    filterQuery={filterQuery}
                                                    icon={IconNames.FLOW_LINEAR}
                                                    iconColour='tensor'
                                                    tags={
                                                        isValidNumber(tensor.buffer_type) &&
                                                        BufferTypeLabel[tensor.buffer_type]
                                                            ? [
                                                                  {
                                                                      htmlTitle: BufferTypeLabel[tensor.buffer_type],
                                                                  },
                                                              ]
                                                            : undefined
                                                    }
                                                >
                                                    {tensor.consumers.length > MAX_NUM_CONSUMERS ? (
                                                        <Tooltip
                                                            content={`Unusually high number of consumers (${tensor.consumers.length})`}
                                                            position={PopoverPosition.TOP}
                                                            className='high-number-consumers'
                                                        >
                                                            <Icon
                                                                icon={IconNames.ISSUE}
                                                                intent={HIGH_CONSUMER_INTENT}
                                                                title='Unusually high number of consumers'
                                                            />
                                                        </Tooltip>
                                                    ) : null}

                                                    {isLateDeallocated ? (
                                                        <Tooltip
                                                            content='Tensor has an opportunity for earlier deallocation'
                                                            position={PopoverPosition.TOP}
                                                            className='high-number-consumers'
                                                        >
                                                            <Icon
                                                                icon={IconNames.OUTDATED}
                                                                intent={Intent.WARNING}
                                                                title='Tensor has an opportunity for earlier deallocation'
                                                            />
                                                        </Tooltip>
                                                    ) : null}

                                                    {isValidNumber(tensor.size) ? (
                                                        <span className='tensor-size'>
                                                            {formatMemorySize(tensor.size)}
                                                        </span>
                                                    ) : null}
                                                </ListItem>
                                            }
                                            isOpen={!!expandedItems?.includes(tensor.id)}
                                            additionalElements={
                                                tensor.buffer_type === BufferType.DRAM ||
                                                tensor.buffer_type === BufferType.L1 ? (
                                                    <Button
                                                        className='buffer-view'
                                                        onClick={() => {
                                                            recordDrilldownOpened(DrilldownTarget.BUFFER_DETAILS);
                                                            void navigate(`${ROUTES.BUFFERS}`, {
                                                                state: {
                                                                    tensorId: tensor.id,
                                                                    tensorAddress: tensor.address,
                                                                    bufferType: tensor.buffer_type,
                                                                },
                                                            });
                                                        }}
                                                        text='Buffer details'
                                                        intent={Intent.PRIMARY}
                                                        icon={
                                                            <Icon
                                                                icon={IconNames.HORIZONTAL_BAR_CHART}
                                                                size={12}
                                                            />
                                                        }
                                                        size={Size.SMALL}
                                                        variant={ButtonVariant.OUTLINED}
                                                    />
                                                ) : undefined
                                            }
                                        >
                                            <div className='arguments-wrapper'>
                                                <BufferDetails
                                                    tensor={tensor}
                                                    operations={operations}
                                                />
                                            </div>
                                            {tensor.consumers.length > MAX_NUM_CONSUMERS ? (
                                                <p className='arguments-wrapper high-consumer-warning'>
                                                    This tensor has {tensor.consumers.length} consumers, which is
                                                    unusually high and may indicate an issue in the model.
                                                </p>
                                            ) : null}
                                        </Collapsible>
                                    </li>
                                );
                            })
                        ) : (
                            <>
                                {isTensorsLoading || isOperationsLoading ? <LoadingSpinner /> : <p>No results</p>}
                                {error && <div>An error occurred: {getResponseError(error)}</div>}
                            </>
                        )}
                    </ul>
                </div>
            </div>
        </fieldset>
    );
};

const getTensorFilterName = (tensor: Tensor) =>
    `${toReadableShape(tensor.shape)} ${toReadableType(tensor.dtype)} ${tensor.operationIdentifier ? `(${tensor.operationIdentifier})` : ''}`;

export default TensorList;
