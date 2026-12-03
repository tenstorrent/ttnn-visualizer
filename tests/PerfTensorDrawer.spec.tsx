// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { Mock, afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import PerfTensorDrawer from '../src/components/performance/PerfTensorDrawer';
import { TypedPerfTableRow } from '../src/model/PerfTable';
import { OpType } from '../src/definitions/Performance';
import {
    NO_LINKED_OPERATION_TEXT,
    OPERATION_TENSORS_LOADING_TEXT,
    OPERATION_TENSORS_UNAVAILABLE_TEXT,
} from '../src/definitions/PerfTable';
import ROUTES from '../src/definitions/Routes';
import { TEST_IDS } from '../src/definitions/TestIds';
import { useOperationDetailQuery, useOperationSummaries } from '../src/hooks/useAPI';
import { OperationDescription, OperationDetailsData, Tensor } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';
import { selectedPerfRowIdAtom } from '../src/store/app';
import { TestProviders } from './helpers/TestProviders';
import { toOperationSummary } from './helpers/operationSummaries';

vi.mock('../src/hooks/useAPI.tsx', () => ({
    useOperationSummaries: vi.fn(),
    useOperationDetailQuery: vi.fn(),
    useReportMetadata: vi.fn().mockReturnValue({ data: undefined }),
}));

// Stands in for the button, naming the trace it would open.
vi.mock('../src/components/operation-details/SourceFileButton', () => ({
    default: ({
        filePath,
        lineNumber,
        sourceFileId,
        testId,
    }: {
        filePath: string;
        lineNumber: number | null;
        sourceFileId: number | null;
        testId: string;
    }) => <button data-testid={testId}>{`${filePath}:${lineNumber}#${sourceFileId}`}</button>,
}));

vi.mock('../src/hooks/useRemote', () => ({
    default: () => ({
        readRemoteFile: vi.fn().mockResolvedValue({ data: '', error: null, resolvedPath: null }),
        isSourceFileAvailable: vi.fn().mockResolvedValue({ available: false, source: null }),
        persistentState: { selectedConnection: null },
    }),
}));

const tensor: Tensor = {
    id: 100,
    address: 4096,
    buffer_type: BufferType.L1,
    producers: [10],
    consumers: [12],
    producerNames: [],
    consumerNames: [],
    shape: 'Shape([1, 32, 32])',
    dtype: 'DataType::BFLOAT16',
    layout: 'Layout::TILE',
    memory_config: null,
    device_id: 0,
    comparison: null,
    io: 'input',
    size: 2048,
};

const matmulOp: OperationDescription = {
    id: 11,
    name: 'matmul_op',
    inputs: [tensor],
    outputs: [{ ...tensor, id: 101, io: 'output', producers: [11], consumers: [] }],
    stack_trace: 'File "/models/matmul.py", line 10, in forward\n    return ttnn.matmul(a, b)',
    stack_trace_source_file_id: 3,
    device_operations: [],
    operationFileIdentifier: 'matmul.cpp',
    error: null,
    duration: 1,
    arguments: [],
    processedConnections: [],
    deviceOperationNameList: ['Matmul'],
};

const makeRow = (
    overrides: Partial<TypedPerfTableRow> & Pick<TypedPerfTableRow, 'id' | 'raw_op_code'>,
): TypedPerfTableRow =>
    ({
        op_type: OpType.DEVICE_OP,
        op_code: overrides.raw_op_code,
        advice: [],
        bound: null,
        isFirstHashOccurrence: true,
        ...overrides,
    }) as unknown as TypedPerfTableRow;

const mappedRow = makeRow({ id: 1, raw_op_code: 'Matmul', op: 11 });
const unmappedRow = makeRow({ id: 2, raw_op_code: 'Reshape', op: undefined });

afterEach(cleanup);

const matmulDetail = { ...matmulOp, buffers: [], buffersSummary: [], l1_sizes: [] } as OperationDetailsData;

interface DetailResult {
    data: OperationDetailsData | undefined;
    isLoading: boolean;
    isError: boolean;
}

const mockDetail = (result: DetailResult) =>
    (useOperationDetailQuery as Mock).mockImplementation((id: number | null) =>
        id === matmulOp.id ? result : { data: undefined, isLoading: false, isError: false },
    );

beforeEach(() => {
    (useOperationSummaries as Mock).mockReturnValue({ data: [toOperationSummary(matmulOp)] });
    mockDetail({ data: matmulDetail, isLoading: false, isError: false });
});

const renderMapped = () =>
    render(
        <TestProviders initialAtomValues={[[selectedPerfRowIdAtom, mappedRow.id]]}>
            <PerfTensorDrawer rows={[mappedRow]} />
        </TestProviders>,
    );

describe('PerfTensorDrawer', () => {
    it('renders the operation link and tensor panel when the selected row maps to an op', () => {
        render(
            <TestProviders initialAtomValues={[[selectedPerfRowIdAtom, mappedRow.id]]}>
                <PerfTensorDrawer rows={[mappedRow]} />
            </TestProviders>,
        );

        expect(screen.getByTestId(TEST_IDS.PERF_TENSOR_DRAWER)).toBeInTheDocument();
        expect(screen.getByRole('heading', { name: /11\s+matmul_op/ })).toBeInTheDocument();

        expect(screen.getByRole('button', { name: 'Memory Details' })).toBeInTheDocument();
        expect(screen.getByTestId(TEST_IDS.SHOW_OPERATION_SOURCE_BUTTON)).toBeInTheDocument();

        // Labelled from the summary's call site, as the full list's `operationFileIdentifier` was.
        const opLink = screen.getByRole('link', { name: /11 matmul_op \(matmul\.py:10\)/i });
        expect(opLink).toHaveAttribute('href', `${ROUTES.OPERATIONS}/11`);

        expect(screen.getByText('Inputs')).toBeInTheDocument();
        expect(screen.getByText('Outputs')).toBeInTheDocument();
        expect(screen.getByText('100')).toBeInTheDocument();
        expect(screen.getByText('101')).toBeInTheDocument();
    });

    it('reads only the selected operation, never the whole operations list', () => {
        renderMapped();

        expect(useOperationDetailQuery).toHaveBeenCalledWith(matmulOp.id);
    });

    it('requests nothing while no row is selected', () => {
        render(
            <TestProviders>
                <PerfTensorDrawer rows={[mappedRow]} />
            </TestProviders>,
        );

        expect(useOperationDetailQuery).toHaveBeenLastCalledWith(null);
    });

    it("titles the drawer from the summary while the operation's tensors load", () => {
        mockDetail({ data: undefined, isLoading: true, isError: false });
        renderMapped();

        expect(screen.getByRole('heading', { name: /11\s+matmul_op/ })).toBeInTheDocument();
        expect(screen.getByRole('progressbar', { name: OPERATION_TENSORS_LOADING_TEXT })).toBeInTheDocument();
        expect(screen.queryByText('Inputs')).not.toBeInTheDocument();
        expect(screen.queryByText(`${OPERATION_TENSORS_UNAVAILABLE_TEXT}.`)).not.toBeInTheDocument();
    });

    // The summary names the call site, so the button needs no detail, and opens one trace. #2460
    it.each([
        ['while the detail loads', { data: undefined, isLoading: true, isError: false }],
        ['when the detail fails', { data: undefined, isLoading: false, isError: true }],
        [
            "when the detail's trace differs",
            {
                data: {
                    ...matmulDetail,
                    stack_trace: 'File "/models/other.py", line 99, in forward\n    pass',
                    stack_trace_source_file_id: 8,
                },
                isLoading: false,
                isError: false,
            },
        ],
    ])("opens the summary's call site and source file %s", (_, detail) => {
        mockDetail(detail);
        renderMapped();

        expect(screen.getByTestId(TEST_IDS.SHOW_OPERATION_SOURCE_BUTTON)).toHaveTextContent('/models/matmul.py:10#3');
    });

    it("says the tensors could not be read rather than showing none when the operation's detail fails", () => {
        mockDetail({ data: undefined, isLoading: false, isError: true });
        renderMapped();

        expect(screen.getByText(`${OPERATION_TENSORS_UNAVAILABLE_TEXT}.`)).toBeInTheDocument();
        expect(screen.queryByText('Inputs')).not.toBeInTheDocument();
    });

    it("never shows another operation's tensors under the selected operation", () => {
        mockDetail({ data: { ...matmulDetail, id: 99 }, isLoading: false, isError: false });
        renderMapped();

        expect(screen.getByRole('heading', { name: /11\s+matmul_op/ })).toBeInTheDocument();
        expect(screen.queryByText('Inputs')).not.toBeInTheDocument();
        expect(screen.queryByText(`${OPERATION_TENSORS_UNAVAILABLE_TEXT}.`)).not.toBeInTheDocument();
    });

    // The whole list never carried a tensor's comparison; the operation's own detail does.
    it("shows a tensor's PCC from the operation's detail", () => {
        const local = { actual_pcc: 0.987654, desired_pcc: 0.99, golden_tensor_id: 1, matches: 0, tensor_id: 100 };
        const comparison: NonNullable<Tensor['comparison']> = { local };
        mockDetail({
            data: { ...matmulDetail, inputs: [{ ...tensor, comparison }] },
            isLoading: false,
            isError: false,
        });
        renderMapped();

        expect(screen.getByText('Matches Locally')).toBeInTheDocument();
        expect(screen.getByText(/0\.9877/)).toBeInTheDocument();
    });

    // The detail sends only the comparisons the report recorded: here only the global one.
    it("shows a tensor's global PCC when it has no local comparison", () => {
        const global = { actual_pcc: 0.912345, desired_pcc: 0.99, golden_tensor_id: 1, matches: 0, tensor_id: 100 };
        mockDetail({
            data: { ...matmulDetail, inputs: [{ ...tensor, comparison: { global } }] },
            isLoading: false,
            isError: false,
        });
        renderMapped();

        expect(screen.getByText('Matches Globally')).toBeInTheDocument();
        expect(screen.queryByText('Matches Locally')).not.toBeInTheDocument();
    });

    it('shows the empty-state message when the selected row has no matching operation', () => {
        render(
            <TestProviders initialAtomValues={[[selectedPerfRowIdAtom, unmappedRow.id]]}>
                <PerfTensorDrawer rows={[unmappedRow]} />
            </TestProviders>,
        );

        expect(NO_LINKED_OPERATION_TEXT).toMatch(/memory report operation/i);
        expect(NO_LINKED_OPERATION_TEXT).not.toMatch(/\.$/);
        expect(screen.getByText(`${NO_LINKED_OPERATION_TEXT}.`)).toBeInTheDocument();
        expect(screen.queryByRole('button', { name: 'Memory Details' })).not.toBeInTheDocument();
        expect(screen.queryByRole('link', { name: /matmul_op/i })).not.toBeInTheDocument();
    });
});
