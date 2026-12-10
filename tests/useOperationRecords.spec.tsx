// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

/**
 * `GET /api/operation-records` is the whole operations list without captured graphs or stack
 * trace text (#2460). Its fetcher must hand the views the same labels, tensors and arguments
 * `fetchOperations` does, with the call site standing in for the trace; and `useTensors` must
 * read producer labels from it through the query cache, never from `/api/operations`.
 */

import { cleanup, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Provider, createStore } from 'jotai';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { resetMemoryReportReads, useOperationRecords, useTensors } from '../src/hooks/useAPI';
import { OPERATION_RECORDS_QUERY_KEY } from '../src/definitions/ReportQueryKeys';
import { activeProfilerReportAtom } from '../src/store/app';
import axiosInstance from '../src/libs/axiosInstance';
import Endpoints from '../src/definitions/Endpoints';
import { getCallSiteFrame, getOperationFileIdentifier } from '../src/functions/stackTraceSource';
import parseMemoryConfig from '../src/functions/parseMemoryConfig';
import { OperationRecord } from '../src/model/APIData';
import { BufferType } from '../src/model/BufferType';
import { buildTensor } from './helpers/operationDetailsFixtures';
import { makeMemoryConfigArgument } from './helpers/operationDescription';

vi.mock('../src/libs/axiosInstance', () => ({
    default: {
        get: vi.fn(),
    },
    getOrCreateInstanceId: () => 'test-instance',
}));

const ACTIVE_REPORT = { path: 'testPath', reportName: 'test' };
const TRACE = '  File "/models/demo/model.py", line 42, in forward\n    x = ttnn.add(a, b)\n';
const MEMORY_CONFIG = makeMemoryConfigArgument('L1').value;
const PRODUCED = buildTensor({ id: 10, producers: [1], consumers: [2] });

// As the server sends them: no label, `io` or `parsedValue` yet, hence the cast.
const RAW_RECORDS = [
    {
        id: 1,
        name: 'ttnn.to_device',
        rank: 0,
        duration: 1,
        inputs: [],
        outputs: [PRODUCED],
        arguments: [{ name: 'memory_config', value: MEMORY_CONFIG }],
        call_site: getCallSiteFrame(TRACE),
        stack_trace_source_file_id: 7,
        error: null,
    },
    {
        id: 2,
        name: 'ttnn.add',
        rank: 0,
        duration: 1,
        inputs: [PRODUCED],
        outputs: [],
        arguments: [],
        call_site: null,
        stack_trace_source_file_id: null,
        error: null,
    },
] as unknown as OperationRecord[];

const envelope = (operations: OperationRecord[], hasMore = false) => ({
    operations,
    next_cursor: hasMore ? 'next' : null,
    has_more: hasMore,
    total_count: operations.length + (hasMore ? 1 : 0),
});

const answer = (records: ReturnType<typeof envelope>, tensors: unknown[] = []) =>
    vi.mocked(axiosInstance.get).mockImplementation((url) => {
        if (String(url) === Endpoints.OPERATION_RECORDS) {
            return Promise.resolve({ data: structuredClone(records) });
        }

        if (String(url) === Endpoints.TENSOR_LIST) {
            return Promise.resolve({ data: structuredClone(tensors) });
        }

        return Promise.resolve({ data: [] });
    });

const requestedUrls = () => vi.mocked(axiosInstance.get).mock.calls.map(([url]) => String(url));

const renderWithReport = <T,>(hook: () => T) => {
    const store = createStore();
    store.set(activeProfilerReportAtom, ACTIVE_REPORT);
    const queryClient = new QueryClient();

    return renderHook(hook, {
        wrapper: ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={queryClient}>
                <Provider store={store}>{children}</Provider>
            </QueryClientProvider>
        ),
    });
};

beforeEach(() => {
    vi.clearAllMocks();
});

afterEach(cleanup);

describe('useOperationRecords', () => {
    it('labels each operation from its call site as the full list labels it from the trace', async () => {
        answer(envelope(RAW_RECORDS));
        const { result } = renderWithReport(() => useOperationRecords());

        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        const [toDevice, add] = result.current.data!;
        expect(toDevice.operationFileIdentifier).toBe(getOperationFileIdentifier(TRACE));
        expect(toDevice.operationFileIdentifier).toBe('model.py:42');
        expect(add.operationFileIdentifier).toBe('');
    });

    it('stamps outputs with their producer and shares them with the inputs that read them', async () => {
        answer(envelope(RAW_RECORDS));
        const { result } = renderWithReport(() => useOperationRecords());

        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        const [toDevice, add] = result.current.data!;
        expect(toDevice.outputs[0]).toMatchObject({
            io: 'output',
            operationIdentifier: '1 ttnn.to_device model.py:42',
        });
        expect(add.inputs[0]).toMatchObject({ io: 'input', operationIdentifier: '1 ttnn.to_device model.py:42' });
    });

    it('parses memory config arguments', async () => {
        answer(envelope(RAW_RECORDS));
        const { result } = renderWithReport(() => useOperationRecords());

        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        expect(result.current.data![0].arguments[0].parsedValue).toEqual(parseMemoryConfig(MEMORY_CONFIG));
    });

    it('refuses a paged answer rather than read its first page as the whole report', async () => {
        answer(envelope(RAW_RECORDS, true));
        const { result } = renderWithReport(() => useOperationRecords());

        await waitFor(() => expect(result.current.isError).toBe(true));
    });

    it('refuses a body that is not a page of operations with an error naming the route', async () => {
        // A truncated response reaches the fetcher as the unparsed text.
        vi.mocked(axiosInstance.get).mockResolvedValue({ data: '{"operations": [{"id": 1' });
        const { result } = renderWithReport(() => useOperationRecords());

        await waitFor(() => expect(result.current.isError).toBe(true));

        expect(result.current.error?.message).toBe(
            `${Endpoints.OPERATION_RECORDS} sent string where a page of operations was expected`,
        );
    });

    it('is read again when the report is chosen again', async () => {
        const queryClient = new QueryClient();
        queryClient.setQueryData([OPERATION_RECORDS_QUERY_KEY, ACTIVE_REPORT.path], RAW_RECORDS);

        await resetMemoryReportReads(queryClient, ACTIVE_REPORT.path);

        expect(queryClient.getQueryData([OPERATION_RECORDS_QUERY_KEY, ACTIVE_REPORT.path])).toBeUndefined();
    });
});

describe('useTensors', () => {
    it('labels a produced tensor from the records and never requests the whole operations list', async () => {
        answer(envelope(RAW_RECORDS), [{ ...PRODUCED }]);
        const { result } = renderWithReport(() => ({ tensors: useTensors(), records: useOperationRecords() }));

        await waitFor(() => expect(result.current.tensors.isSuccess && result.current.records.isSuccess).toBe(true));

        expect(result.current.tensors.data![0].operationIdentifier).toBe('1 ttnn.to_device model.py:42');
        expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
        // The records are read once, through the cache both hooks share.
        expect(requestedUrls().filter((url) => url === Endpoints.OPERATION_RECORDS)).toHaveLength(1);
    });

    it('labels from the first operation with the producer id when a capture repeats it', async () => {
        // A capture that runs into the next file's id range repeats an id, both operations writing tensor 10.
        const repeated = { ...RAW_RECORDS[0], name: 'ttnn.repeated', call_site: null } as OperationRecord;
        answer(envelope([RAW_RECORDS[0], repeated]), [{ ...PRODUCED }]);
        const { result } = renderWithReport(() => useTensors());

        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        expect(result.current.data![0].operationIdentifier).toBe('1 ttnn.to_device model.py:42');
    });

    it('reads no operations when no tensor has a producer', async () => {
        answer(envelope(RAW_RECORDS), [buildTensor({ id: 20, buffer_type: BufferType.L1_SMALL })]);
        const { result } = renderWithReport(() => useTensors(BufferType.L1_SMALL));

        await waitFor(() => expect(result.current.isSuccess).toBe(true));

        expect(requestedUrls()).not.toContain(Endpoints.OPERATION_RECORDS);
        expect(requestedUrls()).not.toContain(Endpoints.OPERATIONS_LIST);
    });
});
