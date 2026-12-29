// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { cleanup, render, screen, within } from '@testing-library/react';
import { MemoryRouter } from 'react-router';

import type { OperationRecord, OperationSummary } from '../src/model/APIData';

// Recorded rather than rendered: the real button probes the backend for the file.
const { sourceButtonProps } = vi.hoisted(() => ({
    sourceButtonProps: [] as { filePath: string; sourceFileId: number | null; lineNumber: number | null }[],
}));

vi.mock('../src/components/operation-details/SourceFileButton', () => ({
    default: (props: { filePath: string; sourceFileId: number | null; lineNumber: number | null }) => {
        sourceButtonProps.push(props);
        return <button type='button'>View source</button>;
    },
}));

/* eslint-disable import/first */
import OpGraphInfoPanel from '../src/components/operation-graph/OpGraphInfoPanel';
/* eslint-enable import/first */

const OPERATION = {
    id: 7,
    name: 'ttnn.linear',
    operationFileIdentifier: 'model.py:42',
    inputs: [],
    outputs: [],
    arguments: [],
    call_site: { file: 'model.py', line: 42, function: 'forward' },
    stack_trace_source_file_id: 3,
} as unknown as OperationRecord;

const SUMMARY = {
    id: OPERATION.id,
    device_operation_names: ['MatmulDeviceOperation', 'Tensor::deallocate'],
} as unknown as OperationSummary;

const renderPanel = (summaryById: ReadonlyMap<number, OperationSummary>) =>
    render(
        <MemoryRouter>
            <OpGraphInfoPanel
                operationId={OPERATION.id}
                operationById={new Map([[OPERATION.id, OPERATION]])}
                summaryById={summaryById}
                operationNamesById={new Map([[OPERATION.id, OPERATION.name]])}
                onLocateOperation={vi.fn()}
                isPerfOverlayActive={false}
            />
        </MemoryRouter>,
    );

afterEach(() => {
    cleanup();
    sourceButtonProps.length = 0;
});

// The panel reads a record and the operation's summary, never its captured graph. #2460
describe('op graph operation panel, from records and summaries', () => {
    it("lists the device operations the operation's summary names", () => {
        renderPanel(new Map([[OPERATION.id, SUMMARY]]));

        const list = screen.getByText('MatmulDeviceOperation()').closest('ul');
        expect(list).not.toBeNull();
        expect(
            within(list as HTMLElement)
                .getAllByRole('listitem')
                .map((item) => item.textContent),
        ).toEqual(['MatmulDeviceOperation()', 'Tensor::deallocate()']);
    });

    it('lists none for an operation without a summary', () => {
        renderPanel(new Map());

        expect(screen.getByText('No device operations.')).toBeInTheDocument();
    });

    it("offers the source at the record's call site", () => {
        renderPanel(new Map([[OPERATION.id, SUMMARY]]));

        expect(screen.getByRole('button', { name: 'View source' })).toBeInTheDocument();
        expect(sourceButtonProps.at(-1)).toMatchObject({ filePath: 'model.py', sourceFileId: 3, lineNumber: 42 });
    });
});
