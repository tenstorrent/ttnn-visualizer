// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import { useAtomValue } from 'jotai';
import { afterEach, describe, expect, it } from 'vitest';
import { Button } from '@blueprintjs/core';
import { BufferType } from '../src/model/BufferType';
import { DeviceOperationLayoutTypes } from '../src/model/APIData';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { OperationCategories } from '../src/definitions/StackedPerfTable';
import { useResetPerfTableSessionState } from '../src/hooks/useResetPerfTableSessionState';
import {
    PERF_CHIP_FILTER_ATOMS,
    PERF_CHIP_FILTER_KEYS,
    PerfChipFilterKey,
    durationBucketFilterListAtom,
    perfChipFilterSelectionsAtom,
    selectedPerfRowIdAtom,
} from '../src/store/app';
import { AtomProviderInitialValues } from './helpers/atomProvider';
import { TestProviders } from './helpers/TestProviders';

// Mapped over every key, so a new chip filter fails to compile here until its reset is tested.
const SAMPLE_VALUE_BY_KEY: { [K in PerfChipFilterKey]: TypedPerfTableRow[K] } = {
    raw_op_code: 'Matmul',
    math_fidelity: 'HiFi4',
    buffer_type: BufferType.L1,
    layout: DeviceOperationLayoutTypes.TILE,
    op_category: OperationCategories.CCL,
};

const SEEDED_STATE: AtomProviderInitialValues = [
    [selectedPerfRowIdAtom, 42],
    ...PERF_CHIP_FILTER_KEYS.map((key): AtomProviderInitialValues[number] => [
        PERF_CHIP_FILTER_ATOMS[key],
        [SAMPLE_VALUE_BY_KEY[key]],
    ]),
    [durationBucketFilterListAtom, [10]],
];

const getChipFilterTestId = (key: PerfChipFilterKey) => `chip-filter-${key}`;

function Probe() {
    const resetPerfTableSessionState = useResetPerfTableSessionState();
    const chipFilterSelections = useAtomValue(perfChipFilterSelectionsAtom);

    return (
        <div>
            <span data-testid='selected-row'>{String(useAtomValue(selectedPerfRowIdAtom))}</span>
            {PERF_CHIP_FILTER_KEYS.map((key) => (
                <span
                    key={key}
                    data-testid={getChipFilterTestId(key)}
                >
                    {chipFilterSelections[key].join(',')}
                </span>
            ))}
            <span data-testid='duration-filter'>{useAtomValue(durationBucketFilterListAtom).join(',')}</span>
            <Button
                type='button'
                onClick={resetPerfTableSessionState}
            >
                reset
            </Button>
        </div>
    );
}

afterEach(() => {
    cleanup();
});

describe('useResetPerfTableSessionState', () => {
    it('clears the row selection and every chip filter', () => {
        render(
            <TestProviders initialAtomValues={SEEDED_STATE}>
                <Probe />
            </TestProviders>,
        );

        // Guards against the reset passing vacuously because the atoms were never seeded
        PERF_CHIP_FILTER_KEYS.forEach((key) => {
            expect(screen.getByTestId(getChipFilterTestId(key))).toHaveTextContent(String(SAMPLE_VALUE_BY_KEY[key]));
        });
        expect(screen.getByTestId('duration-filter')).toHaveTextContent('10');

        fireEvent.click(screen.getByRole('button', { name: 'reset' }));

        expect(screen.getByTestId('selected-row')).toHaveTextContent('null');
        PERF_CHIP_FILTER_KEYS.forEach((key) => {
            expect(screen.getByTestId(getChipFilterTestId(key)).textContent).toBe('');
        });
        expect(screen.getByTestId('duration-filter').textContent).toBe('');
    });
});
