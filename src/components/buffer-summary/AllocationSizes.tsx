// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { ChangeEvent, useCallback, useMemo, useState } from 'react';
import { useAtom, useAtomValue } from 'jotai';
import { Button, ButtonVariant, Callout, HTMLSelect, Intent, Size } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import AllocationSizeHistogram from './AllocationSizeHistogram';
import AllocationTable from './AllocationTable';
import GlobalSwitch from '../GlobalSwitch';
import LoadingSpinner from '../LoadingSpinner';
import { SMALL_ALLOCATION_THRESHOLD_BYTES } from '../../definitions/AllocationSizes';
import { TEST_IDS } from '../../definitions/TestIds';
import { buildAllocationSizeHistogram } from '../../functions/allocationSizes';
import { formatOperationIdLabel, formatPowerOfTwoBytesRange, formatShareOfTotal } from '../../functions/formatting';
import getResponseError from '../../functions/getResponseError';
import { formatMemorySize, formatSize } from '../../functions/math';
import { useOperationRecords } from '../../hooks/useAPI';
import { useAllocationSizes } from '../../hooks/useAllocationSizes';
import { activeProfilerReportAtom, showHexAtom } from '../../store/app';
import 'styles/components/AllocationSizes.scss';

const ALL_SIZES_VALUE = '';

function AllocationSizes() {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const { allocations, isLoading, error } = useAllocationSizes();
    const [showHex, setShowHex] = useAtom(showHexAtom);
    const { data: operations } = useOperationRecords();
    const reportPath = activeProfilerReport?.path ?? null;
    const [requestedExponent, setRequestedExponent] = useState<number | null>(null);
    const [filteredReportPath, setFilteredReportPath] = useState<string | null>(reportPath);

    // Another report drops the filter, including on a return to the report that set it.
    if (filteredReportPath !== reportPath) {
        setFilteredReportPath(reportPath);
        setRequestedExponent(null);
    }

    const handleSelectBucket = useCallback((exponent: number | null) => setRequestedExponent(exponent), []);

    const handleSizeChange = useCallback(
        (event: ChangeEvent<HTMLSelectElement>) =>
            setRequestedExponent(
                event.currentTarget.value === ALL_SIZES_VALUE ? null : Number(event.currentTarget.value),
            ),
        [],
    );

    const handleClearFilter = useCallback(() => setRequestedExponent(null), []);

    const histogram = useMemo(() => buildAllocationSizeHistogram(allocations ?? []), [allocations]);

    // Labelled as the buffer summary plot labels operations, with the call site on multi-file reports.
    const operationLabelById = useMemo(
        () =>
            new Map<number, string>(
                (operations ?? []).map((operation) => [
                    operation.id,
                    formatOperationIdLabel(operation.id, operation.name, operation.operationFileIdentifier),
                ]),
            ),
        [operations],
    );

    const selectedBucket = histogram.buckets.find((bucket) => bucket.exponent === requestedExponent) ?? null;
    const selectedExponent = selectedBucket?.exponent ?? null;
    const listedAllocations = selectedBucket?.allocations ?? allocations ?? [];

    if (activeProfilerReport === null) {
        return <p className='allocation-sizes-empty'>Select a memory report to see its allocation sizes.</p>;
    }

    if (error) {
        return (
            <Callout
                intent={Intent.WARNING}
                title='Could not count allocations'
            >
                <p>
                    {`We've been unable to load the buffer or operation data for /${activeProfilerReport.path}.`}
                    <br />
                    {getResponseError(error)}
                </p>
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
                Counts L1, L1 Small and DRAM buffers from the per-operation snapshots and circular buffers from the
                captured graph, merging devices. A buffer counts once from the operation it first appears at until it
                leaves the snapshot. Snapshots miss a buffer an operation allocates and frees itself, and read one
                replaced by a same-sized buffer at the same address as a single allocation. Sizes are per bank, or per
                core for a circular buffer.
            </p>

            <AllocationSizeHistogram
                histogram={histogram}
                selectedExponent={selectedExponent}
                onSelectBucket={handleSelectBucket}
                operationLabelById={operationLabelById}
            />

            <div className='allocation-sizes-filter'>
                <HTMLSelect
                    aria-label='Allocation size'
                    value={selectedExponent === null ? ALL_SIZES_VALUE : String(selectedExponent)}
                    onChange={handleSizeChange}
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
                    onClick={handleClearFilter}
                >
                    Clear size filter
                </Button>

                <GlobalSwitch
                    label='Use Hex'
                    checked={showHex}
                    onChange={setShowHex}
                />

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
                operationLabelById={operationLabelById}
            />
        </div>
    );
}

export default AllocationSizes;
