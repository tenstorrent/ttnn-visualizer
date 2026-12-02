// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useMemo, useState } from 'react';
import { useAtomValue } from 'jotai';
import { Button, ButtonVariant, Callout, HTMLSelect, Intent, Size } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import AllocationSizeHistogram from './AllocationSizeHistogram';
import AllocationTable from './AllocationTable';
import LoadingSpinner from '../LoadingSpinner';
import { SMALL_ALLOCATION_THRESHOLD_BYTES } from '../../definitions/AllocationSizes';
import { TEST_IDS } from '../../definitions/TestIds';
import { buildAllocationSizeHistogram } from '../../functions/allocationSizes';
import { formatPowerOfTwoBytesRange, formatShareOfTotal } from '../../functions/formatting';
import { formatMemorySize, formatSize } from '../../functions/math';
import { useOperationsList } from '../../hooks/useAPI';
import { useAllocationSizes } from '../../hooks/useAllocationSizes';
import { activeProfilerReportAtom } from '../../store/app';
import 'styles/components/AllocationSizes.scss';

const ALL_SIZES_VALUE = '';

function AllocationSizes() {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const { allocations, isLoading, isError } = useAllocationSizes();
    const { data: operations } = useOperationsList();
    const [requestedExponent, setRequestedExponent] = useState<number | null>(null);

    const histogram = useMemo(() => buildAllocationSizeHistogram(allocations ?? []), [allocations]);

    const operationNamesById = useMemo(
        () => new Map<number, string>((operations ?? []).map((operation) => [operation.id, operation.name])),
        [operations],
    );

    // A selection from another report can name a bucket this one does not have.
    const selectedBucket = histogram.buckets.find((bucket) => bucket.exponent === requestedExponent) ?? null;
    const selectedExponent = selectedBucket?.exponent ?? null;
    const listedAllocations = selectedBucket?.allocations ?? allocations ?? [];

    if (activeProfilerReport === null) {
        return <p className='allocation-sizes-empty'>Select a memory report to see its allocation sizes.</p>;
    }

    if (isError) {
        return (
            <Callout
                intent={Intent.WARNING}
                title='Could not count allocations'
            >
                One of the buffer or operation queries this view reads failed. The buffer endpoint declines payloads it
                considers too large to render.
            </Callout>
        );
    }

    if (isLoading || allocations === null) {
        return <LoadingSpinner />;
    }

    if (histogram.totalCount === 0) {
        return <p className='allocation-sizes-empty'>This report records no allocations.</p>;
    }

    return (
        <div
            className='allocation-sizes'
            data-testid={TEST_IDS.ALLOCATION_SIZES}
        >
            <p className='allocation-sizes-headline'>
                <strong>{formatSize(histogram.totalCount)}</strong> allocations over the run,{' '}
                <strong>{formatSize(histogram.smallCount)}</strong> (
                {formatShareOfTotal(histogram.smallCount, histogram.totalCount)}) under{' '}
                {formatMemorySize(SMALL_ALLOCATION_THRESHOLD_BYTES)}
            </p>

            <p className='allocation-sizes-note'>
                A buffer counts once from the operation it first appears at until it leaves the snapshot, merged across
                devices; a circular buffer counts once per allocation in the captured graph. Buffers an operation
                allocates and frees itself never reach a snapshot, so they are not counted. Sizes are per bank, or per
                core for a circular buffer. Click a column to list its allocations.
            </p>

            <AllocationSizeHistogram
                histogram={histogram}
                selectedExponent={selectedExponent}
                onSelectBucket={setRequestedExponent}
                operationNamesById={operationNamesById}
            />

            <div className='allocation-sizes-filter'>
                <HTMLSelect
                    aria-label='Allocation size'
                    value={selectedExponent === null ? ALL_SIZES_VALUE : String(selectedExponent)}
                    onChange={(event) =>
                        setRequestedExponent(
                            event.currentTarget.value === ALL_SIZES_VALUE ? null : Number(event.currentTarget.value),
                        )
                    }
                    options={[
                        { value: ALL_SIZES_VALUE, label: 'All sizes' },
                        ...histogram.buckets.map((bucket) => ({
                            value: String(bucket.exponent),
                            label: `${formatPowerOfTwoBytesRange(bucket.exponent)} (${formatSize(bucket.allocations.length)})`,
                            disabled: bucket.allocations.length === 0,
                        })),
                    ]}
                />

                <Button
                    variant={ButtonVariant.MINIMAL}
                    size={Size.SMALL}
                    icon={IconNames.FILTER_REMOVE}
                    disabled={selectedBucket === null}
                    onClick={() => setRequestedExponent(null)}
                    data-testid={TEST_IDS.ALLOCATION_SIZE_FILTER_CLEAR}
                >
                    Clear size filter
                </Button>

                <span
                    className='allocation-sizes-count'
                    data-testid={TEST_IDS.ALLOCATION_SIZE_COUNT}
                >
                    {selectedBucket
                        ? `Showing ${formatSize(listedAllocations.length)} of ${formatSize(histogram.totalCount)} allocations`
                        : `Showing ${formatSize(histogram.totalCount)} allocations`}
                </span>
            </div>

            <AllocationTable
                allocations={listedAllocations}
                operationNamesById={operationNamesById}
            />
        </div>
    );
}

export default AllocationSizes;
