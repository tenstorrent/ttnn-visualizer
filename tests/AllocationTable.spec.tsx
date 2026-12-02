// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { afterAll, afterEach, beforeAll, describe, expect, it } from 'vitest';
import AllocationTable from '../src/components/buffer-summary/AllocationTable';
import { AllocationKind } from '../src/definitions/AllocationSizes';
import { Allocation } from '../src/model/AllocationSizes';
import { showHexAtom } from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';

// jsdom has no layout, and Blueprint's table renders only the cells that fit the size it measures.
const MEASURED_SIZE_BY_PROPERTY = { clientWidth: 3000, clientHeight: 800, offsetWidth: 3000, offsetHeight: 800 };
const originalDescriptors = new Map<string, PropertyDescriptor | undefined>();

const TENSOR_COLUMN = 3;
const FIRST_OPERATION_COLUMN = 4;

const allocation = (overrides: Partial<Allocation>): Allocation => ({
    kind: AllocationKind.L1,
    address: 4096,
    size: 2048,
    firstOperationId: 1,
    lastOperationId: 3,
    tensorId: null,
    ...overrides,
});

const ALLOCATIONS = [
    allocation({ tensorId: 9, firstOperationId: 2 }),
    allocation({ kind: AllocationKind.CIRCULAR_BUFFER, size: 64, firstOperationId: 1, lastOperationId: 1 }),
    allocation({ tensorId: 4, firstOperationId: 3 }),
];

const mount = (showHex = false) =>
    render(
        <TestProviders initialAtomValues={[[showHexAtom, showHex]]}>
            <AllocationTable
                allocations={ALLOCATIONS}
                operationLabelById={
                    new Map([
                        [1, '1 ttnn.to_device'],
                        [2, '2 ttnn.add (model.py:12)'],
                    ])
                }
            />
        </TestProviders>,
    );

const columnText = (column: number) =>
    [...document.querySelectorAll(`.bp6-table-quadrant-main .bp6-table-body-cells .bp6-table-cell-col-${column}`)].map(
        (cell) => cell.textContent,
    );

const sortBy = (name: string) => fireEvent.click(screen.getAllByRole('button', { name })[0]);

describe('AllocationTable', () => {
    beforeAll(() => {
        Object.entries(MEASURED_SIZE_BY_PROPERTY).forEach(([property, value]) => {
            originalDescriptors.set(property, Object.getOwnPropertyDescriptor(HTMLElement.prototype, property));
            Object.defineProperty(HTMLElement.prototype, property, { configurable: true, get: () => value });
        });
    });

    afterAll(() => {
        // These live on Element.prototype in jsdom, so most have no own descriptor here to put back.
        originalDescriptors.forEach((descriptor, property) => {
            if (descriptor) {
                Object.defineProperty(HTMLElement.prototype, property, descriptor);
            } else {
                Reflect.deleteProperty(HTMLElement.prototype, property);
            }
        });
    });

    afterEach(cleanup);

    it('lists allocations in the order they were made, linking each operation', () => {
        mount();

        expect(columnText(FIRST_OPERATION_COLUMN)).toEqual(['1 ttnn.to_device', '2 ttnn.add (model.py:12)', '3']);
        expect(screen.getAllByRole('link', { name: '2 ttnn.add (model.py:12)' })[0]).toHaveAttribute(
            'href',
            '/operations/2',
        );
        expect(columnText(0)).toEqual(['Circular buffer', 'L1', 'L1']);
        expect(columnText(1)).toEqual(['64 B', '2 KiB', '2 KiB']);
        expect(columnText(TENSOR_COLUMN)).toEqual(['', 'Tensor 9', 'Tensor 4']);
    });

    it('shows addresses in hex when the hex toggle is on', () => {
        mount(true);

        expect(columnText(2)[0]).toBe('0x1000');
    });

    it('sorts by tensor either way, keeping allocations without one last', () => {
        mount();

        sortBy('Tensor');
        expect(columnText(TENSOR_COLUMN)).toEqual(['Tensor 4', 'Tensor 9', '']);

        sortBy('Tensor');
        expect(columnText(TENSOR_COLUMN)).toEqual(['Tensor 9', 'Tensor 4', '']);
    });
});
