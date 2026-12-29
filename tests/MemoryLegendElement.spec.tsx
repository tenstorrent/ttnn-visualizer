// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { cleanup, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { MemoryLegendElement } from '../src/components/operation-details/MemoryLegendElement';
import { isBufferFocusDismissal } from '../src/functions/bufferFocusDismissal';
import { MemoryLegendGroup } from '../src/components/operation-details/MemoryLegendGroup';
import { TEST_IDS } from '../src/definitions/TestIds';
import { buildTensorDeallocationReport } from './helpers/lateDeallocationFixtures';
import { MarkerType } from '../src/model/APIData';
import { StringBufferType } from '../src/model/BufferType';
import { OperationDetails } from '../src/model/OperationDetails';
import { TestProviders } from './helpers/TestProviders';
import { buildOperationDetails } from './helpers/operationDetailsFixtures';

const onLegendClick = vi.fn();

const operationDetails = buildOperationDetails();

type LegendProps = Parameters<typeof MemoryLegendElement>[0];

function renderLegendElement(chunk: LegendProps['chunk'], extraProps: Partial<LegendProps> = {}) {
    const { container } = render(
        <TestProviders>
            <MemoryLegendElement
                chunk={chunk}
                memSize={1024}
                selectedTensorAddress={null}
                operationDetails={operationDetails}
                onLegendClick={onLegendClick}
                {...extraProps}
            />
        </TestProviders>,
    );
    return container;
}

afterEach(cleanup);

describe('MemoryLegendElement legend swatches', () => {
    it.each([
        [MarkerType.L1_START, 'L1 START'],
        [MarkerType.L1_SMALL, 'L1 SMALL'],
    ])('renders a vertical-line swatch for %s markers', (markerType, label) => {
        const container = renderLegendElement({
            address: 0x1000,
            size: 0,
            markerType,
        });

        expect(container.querySelector('.legend-marker-swatch')).toBeInTheDocument();
        expect(container.querySelector('.memory-color-block')).not.toBeInTheDocument();
        expect(container.querySelector('.legend-empty-swatch')).not.toBeInTheDocument();
        expect(screen.getByText(label)).toBeInTheDocument();
    });

    it('renders a dashed swatch for empty memory gaps', () => {
        const container = renderLegendElement({
            address: 0x2000,
            size: 512,
            empty: true,
        });

        expect(container.querySelector('.legend-empty-swatch')).toBeInTheDocument();
        expect(container.querySelector('.memory-color-block')).not.toBeInTheDocument();
        expect(container.querySelector('.legend-marker-swatch')).not.toBeInTheDocument();
        expect(screen.getByText(/Empty space/)).toBeInTheDocument();
    });

    it('renders a filled color block for buffer rows', () => {
        const container = renderLegendElement({
            address: 0x3000,
            size: 256,
        });

        expect(container.querySelector('.memory-color-block')).toBeInTheDocument();
        expect(container.querySelector('.legend-marker-swatch')).not.toBeInTheDocument();
        expect(container.querySelector('.legend-empty-swatch')).not.toBeInTheDocument();
    });
});

describe('MemoryLegendElement and a focused buffer (#2042)', () => {
    it.each<[string, RegExp, LegendProps['chunk']]>([
        ['an empty gap', /Empty space/, { address: 0x2000, size: 512, empty: true }],
        ['a marker', /L1 START/, { address: 0x1000, size: 0, markerType: MarkerType.L1_START }],
    ])('keeps the focus through a click on %s, though the row is no button', (_, text, chunk) => {
        renderLegendElement(chunk);

        expect(isBufferFocusDismissal(screen.getByText(text).closest('.legend-item'))).toBe(false);
    });
});

describe('MemoryLegendElement core count label', () => {
    const chunk = { address: 0x4000, size: 1024 };

    it('renders "x 1 core" for a single-core CB (no bufferType)', () => {
        renderLegendElement(chunk, { numCores: 1 });
        expect(screen.getByText(/x 1 core(?!s)/)).toBeInTheDocument();
    });

    it('renders "x 64 cores" for a multi-core L1 allocation', () => {
        renderLegendElement(chunk, { numCores: 64, bufferType: StringBufferType.L1 });
        expect(screen.getByText(/x 64 cores/)).toBeInTheDocument();
    });

    it('renders "x 1 core" for a single-core L1 allocation', () => {
        renderLegendElement(chunk, { numCores: 1, bufferType: StringBufferType.L1 });
        expect(screen.getByText(/x 1 core(?!s)/)).toBeInTheDocument();
    });

    it('omits the label for DRAM allocations even when numCores is provided', () => {
        renderLegendElement(chunk, { numCores: 1, bufferType: StringBufferType.DRAM });
        expect(screen.queryByText(/x 1 core/)).not.toBeInTheDocument();
        expect(screen.queryByText(/cores?/)).not.toBeInTheDocument();
    });

    it('omits the label for SYSTEM_MEMORY allocations', () => {
        renderLegendElement(chunk, { numCores: 8, bufferType: StringBufferType.SYSTEM_MEMORY });
        expect(screen.queryByText(/cores?/)).not.toBeInTheDocument();
    });

    it('omits the label when numCores is unset', () => {
        renderLegendElement(chunk);
        expect(screen.queryByText(/cores?/)).not.toBeInTheDocument();
    });

    it('omits the label when numCores is zero', () => {
        renderLegendElement(chunk, { numCores: 0 });
        expect(screen.queryByText(/cores?/)).not.toBeInTheDocument();
    });
});

describe('MemoryLegendElement device count label (#1844)', () => {
    const chunk = { address: 0x4000, size: 1024 };

    it('omits the label when deviceCount is unset', () => {
        renderLegendElement(chunk);
        expect(screen.queryByText(/devices?/)).not.toBeInTheDocument();
    });

    it('omits the label for a single device, which is every non-mesh row', () => {
        renderLegendElement(chunk, { deviceCount: 1 });
        expect(screen.queryByText(/devices?/)).not.toBeInTheDocument();
    });

    it('renders "x 8 devices" when a mesh op collapsed eight rows into one', () => {
        renderLegendElement(chunk, { deviceCount: 8 });
        expect(screen.getByText(/x 8 devices/)).toBeInTheDocument();
    });

    it('reads cores then devices when both apply', () => {
        renderLegendElement(chunk, { numCores: 2, bufferType: StringBufferType.L1, deviceCount: 8 });
        expect(screen.getByText(/x 2 cores x 8 devices/)).toBeInTheDocument();
    });

    it('renders the device label on DRAM rows, which drop the core context', () => {
        // Unreachable from the only call site today, but the prop is public and
        // unlike `numCores` it is not gated on the buffer being per-core.
        renderLegendElement(chunk, { numCores: 2, bufferType: StringBufferType.DRAM, deviceCount: 8 });
        expect(screen.queryByText(/cores?/)).not.toBeInTheDocument();
        expect(screen.getByText(/x 8 devices/)).toBeInTheDocument();
    });
});

describe('MemoryLegendElement globally_allocated marker (#1651)', () => {
    const chunk = { address: 0x4000, size: 1024 };

    it('does not render the marker by default', () => {
        renderLegendElement(chunk);

        expect(screen.queryByText('Globally allocated')).not.toBeInTheDocument();
        expect(document.querySelector('.globally-allocated-marker')).not.toBeInTheDocument();
        expect(document.querySelector('.memory-color-block-outline')).not.toBeInTheDocument();
    });

    it('renders the outline-only swatch and marker when isGloballyAllocated is true', () => {
        const container = renderLegendElement(chunk, { isGloballyAllocated: true });

        const swatch = container.querySelector('.memory-color-block') as HTMLElement | null;
        expect(swatch).not.toBeNull();
        expect(swatch).toHaveClass('memory-color-block-outline');
        // Outline-only swatches drop the fill so the colour signal sits on the
        // border instead. The inline style is the source of truth for both.
        expect(swatch!.style.backgroundColor).toBe('transparent');

        expect(screen.getByText('Globally allocated')).toBeInTheDocument();
        const marker = container.querySelector('.globally-allocated-marker');
        expect(marker).toHaveAttribute('aria-label', expect.stringMatching(/Aliased to tensor/i));

        const row = container.querySelector('.legend-item');
        expect(row).toHaveClass('globally-allocated');
    });

    it('puts the slot class on the tooltip anchor, not on the marker inside it', () => {
        // Device Operations positions the marker into a reserved slot. Applied to the
        // inner span it collapsed the wrapper Blueprint measures to 0x0, twelve pixels
        // from the drawn icon, and the tooltip anchored somewhere the cursor was not —
        // it opened and shut as the pointer moved. jsdom computes no layout, so what is
        // pinned here is the hook the stylesheet needs: the class has to be on the
        // anchor for the slot rule to move the anchor with the icon. #2032
        const container = renderLegendElement(chunk, { isGloballyAllocated: true });
        const marker = container.querySelector('.globally-allocated-marker');

        expect(marker?.closest('.globally-allocated-anchor')).not.toBeNull();
        expect(marker).not.toHaveClass('globally-allocated-anchor');
    });

    it('focuses the tensor the row is coloured by, not the bare address', () => {
        // The row takes its colour from the tensor resolved at the address whenever the
        // chunk carries no `tensorId` of its own, which is how Device Operations builds
        // every CB chunk. Sending `undefined` here made `updateBufferFocus` derive a
        // different colour from the address, so nothing ever matched: the row dimmed
        // itself and a toast said it was selected. #2032
        const aliasedTensor = { id: 188, shape: 'Shape([1, 32, 64, 64])', dtype: 'DataType.BFLOAT16' };
        const opDetails = { getTensorForNode: () => aliasedTensor } as unknown as OperationDetails;
        onLegendClick.mockClear();

        const { container } = render(
            <TestProviders>
                <MemoryLegendElement
                    chunk={{ address: 0x1000, size: 128 }}
                    memSize={1024}
                    selectedTensorAddress={null}
                    operationDetails={opDetails}
                    onLegendClick={onLegendClick}
                    isGloballyAllocated
                />
            </TestProviders>,
        );

        (container.querySelector('.legend-item') as HTMLElement).click();

        expect(onLegendClick).toHaveBeenCalledWith(0x1000, 188, undefined);
    });

    it('surfaces the aliased tensor id/shape/dtype in the marker tooltip when a tensor is resolved', () => {
        const aliasedTensor = {
            id: 188,
            shape: 'Shape([1, 32, 64, 64])',
            dtype: 'DataType.BFLOAT16',
        };
        const opDetails = {
            getTensorForNode: () => aliasedTensor,
        } as unknown as OperationDetails;

        render(
            <TestProviders>
                <MemoryLegendElement
                    chunk={chunk}
                    memSize={1024}
                    selectedTensorAddress={null}
                    operationDetails={opDetails}
                    onLegendClick={onLegendClick}
                    isGloballyAllocated
                />
            </TestProviders>,
        );

        // aria-label is the most reliable assertion — Blueprint renders the tooltip lazily on hover.
        const marker = document.querySelector('.globally-allocated-marker');
        expect(marker).toHaveAttribute(
            'aria-label',
            expect.stringMatching(/Aliased to Tensor 188.*\[1, 32, 64, 64\].*bf16/),
        );
    });
});

// A chunk's `tensorId` was resolved within its own memory space; the address can
// name a tensor in another space, so the label must follow the id. #2078
describe('MemoryLegendElement tensor label', () => {
    it('names the tensor the chunk carries, not the one at its address', () => {
        const ownTensor = { id: 20, shape: 'Shape([1, 32])', dtype: 'DataType.BFLOAT16' };
        const addressTensor = { id: 10, shape: 'Shape([1, 32])', dtype: 'DataType.BFLOAT16' };
        const opDetails = {
            getTensorForNode: () => addressTensor,
            tensorListById: new Map([[ownTensor.id, ownTensor]]),
        } as unknown as OperationDetails;

        renderLegendElement({ address: 0x4000, size: 256, tensorId: ownTensor.id }, { operationDetails: opDetails });

        expect(screen.getByText('Tensor 20', { exact: false })).toBeInTheDocument();
        expect(screen.queryByText('Tensor 10', { exact: false })).not.toBeInTheDocument();
    });
});

// The size cell is `text-align: right`, so a cell holding "8 KiB x 32 devices"
// right-aligns the whole string and the size drifts left — measured on op 104 of
// the MoE report as three distinct size right-edges (417 / 451 / 468 at 1900px)
// where the buffer rows all sat at 417. Keeping the multipliers out of that cell
// is what restores one edge for every row. #1879
describe('MemoryLegendElement multiplier placement', () => {
    const cbChunk = { address: 111616, size: 8192 };

    it('keeps the size cell numeric so it can right-align with plain sizes', () => {
        const container = renderLegendElement(cbChunk, { numCores: 46, deviceCount: 32 });

        const sizeCell = container.querySelector(`[data-testid="${TEST_IDS.MEMORY_LEGEND_SIZE}"]`);
        expect(sizeCell).toBeInTheDocument();
        expect(sizeCell?.textContent).toBe('8 KiB');
        expect(sizeCell?.textContent).not.toContain('devices');
        expect(sizeCell?.textContent).not.toContain('cores');
    });

    it('puts both multipliers in the left-aligned description cell', () => {
        const container = renderLegendElement(cbChunk, { numCores: 46, deviceCount: 32 });

        const multipliers = container.querySelector('.legend-description .legend-multipliers');
        expect(multipliers).toBeInTheDocument();
        expect(multipliers?.textContent).toBe('x 46 cores x 32 devices');
    });

    it('renders no multiplier span at all when neither applies', () => {
        // An empty span would still take the description cell's leading gap.
        const container = renderLegendElement(cbChunk);

        expect(container.querySelector('.legend-multipliers')).not.toBeInTheDocument();
    });

    it('carries the device count alone when core count does not apply', () => {
        const container = renderLegendElement(cbChunk, { deviceCount: 32 });

        expect(container.querySelector('.legend-multipliers')?.textContent).toBe('x 32 devices');
    });
});

describe('MemoryLegendElement late deallocation marker (#1862)', () => {
    const chunk = { address: 0x4000, size: 1024 };
    const lateDeallocation = buildTensorDeallocationReport({
        id: 42,
        address: chunk.address,
        lastConsumerOperationId: 7,
        consumerName: 'ttnn.matmul',
    });
    const markerTestId = `${TEST_IDS.LATE_DEALLOC_LEGEND_MARKER}-${chunk.address}`;

    it('names the tensor and its last consumer', () => {
        renderLegendElement(chunk, { lateDeallocation });

        expect(screen.getByTestId(markerTestId)).toHaveAttribute(
            'aria-label',
            'Opportunity to deallocate earlier: tensor 42 — last used by 7 ttnn.matmul',
        );
    });

    it('does not render the marker by default', () => {
        renderLegendElement(chunk);

        expect(screen.queryByTestId(markerTestId)).not.toBeInTheDocument();
    });

    it.each([
        ['empty space', { ...chunk, empty: true }],
        ['a region marker', { ...chunk, size: 0, markerType: MarkerType.L1_START }],
    ])('does not mark %s even when given a report', (_label, markerChunk) => {
        renderLegendElement(markerChunk, { lateDeallocation });

        expect(screen.queryByTestId(markerTestId)).not.toBeInTheDocument();
    });

    // The group's rows are per-device copies of one tensor, so marking each
    // would repeat a single finding once per device.
    it('marks only the header of a multi-device group', () => {
        render(
            <TestProviders>
                <MemoryLegendGroup
                    group={[
                        { ...chunk, device_id: 0 },
                        { ...chunk, device_id: 1 },
                    ]}
                    memSize={1024}
                    selectedTensorAddress={null}
                    operationDetails={operationDetails}
                    onLegendClick={onLegendClick}
                    lateDeallocation={lateDeallocation}
                />
            </TestProviders>,
        );

        // Header plus both device rows are mounted, so a single marker is the
        // header's rather than an artefact of the collapse hiding the rows.
        expect(document.querySelectorAll('.legend-item')).toHaveLength(3);
        expect(screen.getAllByTestId(markerTestId)).toHaveLength(1);
        expect(screen.getByTestId(markerTestId).closest('.group-header')).not.toBeNull();
    });
});
