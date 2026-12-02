// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// One availability answer per file, report and instance, shared by every Source button. #2056

import { act, cleanup, renderHook, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Provider, createStore } from 'jotai';
import type { ReactNode } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ReportKind, ReportSource } from '../src/definitions/EventLogEvent';
import { ReportFolder, ReportLocation } from '../src/definitions/Reports';
import { SourceFileStatus, StackSourceOrigin } from '../src/definitions/StackTrace';
import { ReportChangedError } from '../src/functions/memoryReportRequest';
import { useMarkReportLoadPending } from '../src/hooks/useReportLoadSettlement';
import { useSourceFile } from '../src/hooks/useSourceFile';
import { activeProfilerReportAtom, profilerReportLocationAtom } from '../src/store/app';

const { isSourceFileAvailable, readRemoteFile, instance } = vi.hoisted(() => ({
    isSourceFileAvailable: vi.fn(),
    readRemoteFile: vi.fn(),
    instance: { id: 'instance-a' },
}));

vi.mock('../src/hooks/useRemote', () => ({
    default: () => ({ isSourceFileAvailable, readRemoteFile }),
}));

vi.mock('../src/libs/axiosInstance', async (importOriginal) => ({
    ...(await importOriginal<typeof import('../src/libs/axiosInstance')>()),
    getOrCreateInstanceId: () => instance.id,
}));

const FILE_A = '/models/a.py';
const FILE_B = '/models/b.py';
const SOURCE_FILE_ID = 7;
const REPORT_A: ReportFolder = { path: '/reports/run-a', reportName: 'run-a' };
const REPORT_B: ReportFolder = { path: '/reports/run-b', reportName: 'run-b' };
const AVAILABLE = { available: true, source: StackSourceOrigin.Path };
const REMAPPED = { available: true, source: StackSourceOrigin.Remapped };
const UNAVAILABLE = { available: false, source: null };

let queryClient: QueryClient;
let store: ReturnType<typeof createStore>;

const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={queryClient}>
        <Provider store={store}>{children}</Provider>
    </QueryClientProvider>
);

interface SourceFileProps {
    filePath: string;
    sourceFileId: number | null;
    eager: boolean;
}

const renderSourceFile = ({
    filePath = FILE_A,
    sourceFileId = SOURCE_FILE_ID,
    eager = true,
}: Partial<SourceFileProps> = {}) =>
    renderHook((props: SourceFileProps) => useSourceFile(props.filePath, props.sourceFileId, { eager: props.eager }), {
        wrapper,
        initialProps: { filePath, sourceFileId, eager },
    });

const deferred = <T,>() => {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>((_resolve) => {
        resolve = _resolve;
    });
    return { promise, resolve };
};

beforeEach(() => {
    vi.clearAllMocks();
    instance.id = 'instance-a';
    queryClient = new QueryClient();
    store = createStore();
    store.set(activeProfilerReportAtom, REPORT_A);
    store.set(profilerReportLocationAtom, ReportLocation.LOCAL);
    isSourceFileAvailable.mockResolvedValue(AVAILABLE);
});

afterEach(() => {
    cleanup();
    queryClient.clear();
});

describe('useSourceFile availability', () => {
    it('asks about the file for the active memory report', async () => {
        const { result } = renderSourceFile();

        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Available));
        expect(isSourceFileAvailable).toHaveBeenCalledExactlyOnceWith(FILE_A, 'run-a', SOURCE_FILE_ID);
    });

    it('asks once when a panel unmounts mid-probe and mounts again, as across a graph rebuild', async () => {
        const answer = deferred<typeof AVAILABLE>();
        isSourceFileAvailable.mockReturnValue(answer.promise);

        const first = renderSourceFile();
        await waitFor(() => expect(isSourceFileAvailable).toHaveBeenCalledTimes(1));
        first.unmount();

        const second = renderSourceFile();
        expect(second.result.current.status).toBe(SourceFileStatus.Pending);
        await act(async () => {
            answer.resolve(AVAILABLE);
            await answer.promise;
        });

        await waitFor(() => expect(second.result.current.status).toBe(SourceFileStatus.Available));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(1);
    });

    it('asks once per file when the selection goes A → B → A', async () => {
        isSourceFileAvailable.mockImplementation((filePath: string) =>
            Promise.resolve(filePath === FILE_A ? REMAPPED : UNAVAILABLE),
        );
        const { result, rerender } = renderSourceFile({ sourceFileId: null });
        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Available));

        rerender({ filePath: FILE_B, sourceFileId: null, eager: true });
        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Unavailable));

        rerender({ filePath: FILE_A, sourceFileId: null, eager: true });

        expect(result.current.status).toBe(SourceFileStatus.Available);
        expect(result.current.matchedViaRemap).toBe(true);
        expect(isSourceFileAvailable.mock.calls.map(([filePath]) => filePath)).toEqual([FILE_A, FILE_B]);
    });

    it('keeps an answer however long the selection stays elsewhere', async () => {
        const panel = renderSourceFile();
        await waitFor(() => expect(panel.result.current.status).toBe(SourceFileStatus.Available));

        vi.useFakeTimers();
        try {
            panel.unmount();
            vi.advanceTimersByTime(60 * 60 * 1000);
        } finally {
            vi.useRealTimers();
        }

        expect(renderSourceFile().result.current.status).toBe(SourceFileStatus.Available);
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(1);
    });

    it("answers a Source button's hover probe from another one's answer without asking", async () => {
        const panel = renderSourceFile();
        await waitFor(() => expect(panel.result.current.status).toBe(SourceFileStatus.Available));

        const row = renderSourceFile({ eager: false });
        expect(row.result.current.status).toBe(SourceFileStatus.Unknown);

        await expect(row.result.current.probe()).resolves.toBe(true);

        await waitFor(() => expect(row.result.current.status).toBe(SourceFileStatus.Available));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(1);
    });

    it("leaves a Source button that has not probed as it was, whatever another one's request does", async () => {
        const answer = deferred<typeof REMAPPED>();
        isSourceFileAvailable.mockReturnValue(answer.promise);
        const panel = renderSourceFile();
        await waitFor(() => expect(panel.result.current.status).toBe(SourceFileStatus.Pending));

        const row = renderSourceFile({ eager: false });
        expect(row.result.current.status).toBe(SourceFileStatus.Unknown);

        await act(async () => {
            answer.resolve(REMAPPED);
            await answer.promise;
        });
        await waitFor(() => expect(panel.result.current.status).toBe(SourceFileStatus.Available));

        expect(row.result.current.status).toBe(SourceFileStatus.Unknown);
        expect(row.result.current.matchedViaRemap).toBe(false);
    });

    it('shares one request between Source buttons that probe the same file at once', async () => {
        const first = renderSourceFile({ eager: false });
        const second = renderSourceFile({ eager: false });

        const answers = await Promise.all([first.result.current.probe(), second.result.current.probe()]);

        expect(answers).toEqual([true, true]);
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(1);
    });

    it.each([
        ['another memory report is active', () => store.set(activeProfilerReportAtom, REPORT_B)],
        [
            'the same folder is active from another location',
            () => store.set(profilerReportLocationAtom, ReportLocation.REMOTE),
        ],
        [
            'the instance changes',
            () => {
                instance.id = 'instance-b';
            },
        ],
    ])('asks again when %s', async (_, change) => {
        const { result, rerender } = renderSourceFile();
        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Available));
        isSourceFileAvailable.mockResolvedValue(UNAVAILABLE);

        act(change);
        rerender({ filePath: FILE_A, sourceFileId: SOURCE_FILE_ID, eager: true });

        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Unavailable));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(2);
    });

    it('asks again about a memory report chosen again, as its files may have changed since', async () => {
        isSourceFileAvailable.mockResolvedValueOnce(UNAVAILABLE);
        const props = { filePath: FILE_A, sourceFileId: SOURCE_FILE_ID, eager: true };
        const { result, rerender } = renderSourceFile();
        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Unavailable));
        act(() => store.set(activeProfilerReportAtom, REPORT_B));
        rerender(props);
        await waitFor(() => expect(isSourceFileAvailable).toHaveBeenCalledTimes(2));

        const markReportLoadPending = renderHook(() => useMarkReportLoadPending(), { wrapper }).result.current;
        act(() => {
            store.set(activeProfilerReportAtom, REPORT_A);
            markReportLoadPending(ReportKind.PROFILER, REPORT_A.path, ReportSource.UPLOAD);
        });
        rerender(props);

        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Available));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(3);
    });

    it('keeps no failed request as an answer, so the next mount asks again', async () => {
        isSourceFileAvailable.mockRejectedValueOnce(new Error('Network Error'));
        const first = renderSourceFile();
        await waitFor(() => expect(first.result.current.status).toBe(SourceFileStatus.Unavailable));
        first.unmount();

        const second = renderSourceFile();

        await waitFor(() => expect(second.result.current.status).toBe(SourceFileStatus.Available));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(2);
    });

    it("leaves a Source button that has not probed usable after another one's request failed", async () => {
        isSourceFileAvailable.mockRejectedValueOnce(new Error('Network Error'));
        const panel = renderSourceFile();
        await waitFor(() => expect(panel.result.current.status).toBe(SourceFileStatus.Unavailable));

        const row = renderSourceFile({ eager: false });
        expect(row.result.current.status).toBe(SourceFileStatus.Unknown);

        await expect(row.result.current.probe()).resolves.toBe(true);
        await waitFor(() => expect(row.result.current.status).toBe(SourceFileStatus.Available));
    });

    it.each([
        ['on mount', true],
        ['on hover', false],
    ])('asks once more %s when the answer was for another memory report', async (_, eager) => {
        isSourceFileAvailable.mockRejectedValueOnce(new ReportChangedError('run-a', 'run-b'));
        const { result } = renderSourceFile({ eager });

        if (!eager) {
            await expect(result.current.probe()).resolves.toBe(true);
        }

        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Available));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(2);
    });

    it('asks once for a request that fails', async () => {
        isSourceFileAvailable.mockRejectedValueOnce(new Error('Network Error'));
        const { result } = renderSourceFile();

        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Unavailable));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(1);
    });

    it('shows a hover button nothing about a new file until it probes that one', async () => {
        const { result, rerender } = renderSourceFile({ eager: false });
        await expect(result.current.probe()).resolves.toBe(true);
        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Available));

        rerender({ filePath: FILE_B, sourceFileId: SOURCE_FILE_ID, eager: false });

        expect(result.current.status).toBe(SourceFileStatus.Unknown);
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(1);
        await expect(result.current.probe()).resolves.toBe(true);
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(2);
    });

    it('answers false to a probe whose file changed before the answer came', async () => {
        const answer = deferred<typeof AVAILABLE>();
        isSourceFileAvailable.mockReturnValueOnce(answer.promise);
        const { result, rerender } = renderSourceFile({ eager: false });
        const probing = result.current.probe();

        rerender({ filePath: FILE_B, sourceFileId: SOURCE_FILE_ID, eager: false });
        await act(async () => {
            answer.resolve(AVAILABLE);
            await answer.promise;
        });

        await expect(probing).resolves.toBe(false);
    });

    it('answers false to a probe whose file changed and changed back before the answer came', async () => {
        const answer = deferred<typeof AVAILABLE>();
        isSourceFileAvailable.mockReturnValueOnce(answer.promise);
        const { result, rerender } = renderSourceFile({ eager: false });
        const probing = result.current.probe();

        rerender({ filePath: FILE_B, sourceFileId: SOURCE_FILE_ID, eager: false });
        rerender({ filePath: FILE_A, sourceFileId: SOURCE_FILE_ID, eager: false });
        await act(async () => {
            answer.resolve(AVAILABLE);
            await answer.promise;
        });

        await expect(probing).resolves.toBe(false);
    });

    it('answers false to a probe whose Source button unmounted before the answer came', async () => {
        const answer = deferred<typeof AVAILABLE>();
        isSourceFileAvailable.mockReturnValueOnce(answer.promise);
        const { result, unmount } = renderSourceFile({ eager: false });
        const probing = result.current.probe();

        unmount();
        await act(async () => {
            answer.resolve(AVAILABLE);
            await answer.promise;
        });

        await expect(probing).resolves.toBe(false);
    });

    it('answers false to a probe whose memory report changed before the answer came', async () => {
        const answer = deferred<typeof AVAILABLE>();
        isSourceFileAvailable.mockReturnValueOnce(answer.promise);
        const { result, rerender } = renderSourceFile({ eager: false });
        const probing = result.current.probe();

        act(() => store.set(activeProfilerReportAtom, REPORT_B));
        rerender({ filePath: FILE_A, sourceFileId: SOURCE_FILE_ID, eager: false });
        await act(async () => {
            answer.resolve(AVAILABLE);
            await answer.promise;
        });

        await expect(probing).resolves.toBe(false);
    });

    it('leaves a hover button asking nothing when its report is chosen again, until it probes', async () => {
        isSourceFileAvailable.mockResolvedValueOnce(UNAVAILABLE);
        const { result } = renderSourceFile({ eager: false });
        await expect(result.current.probe()).resolves.toBe(false);
        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Unavailable));

        const markReportLoadPending = renderHook(() => useMarkReportLoadPending(), { wrapper }).result.current;
        act(() => markReportLoadPending(ReportKind.PROFILER, REPORT_A.path, ReportSource.UPLOAD));

        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Unknown));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(1);
        await expect(result.current.probe()).resolves.toBe(true);
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(2);
    });

    it('asks again on the next probe after a failed one', async () => {
        isSourceFileAvailable.mockRejectedValueOnce(new Error('Network Error'));
        const { result } = renderSourceFile({ eager: false });
        await expect(result.current.probe()).resolves.toBe(false);

        await expect(result.current.probe()).resolves.toBe(true);

        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Available));
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(2);
    });

    it('marks a Source button with no file to look for unavailable, without asking', async () => {
        const { result } = renderSourceFile({ filePath: '', sourceFileId: null });

        expect(result.current.status).toBe(SourceFileStatus.Unavailable);
        await expect(result.current.probe()).resolves.toBe(false);
        expect(isSourceFileAvailable).not.toHaveBeenCalled();
    });

    it('marks a Source button unavailable when its own hover probe fails', async () => {
        isSourceFileAvailable.mockRejectedValueOnce(new Error('Network Error'));
        const { result } = renderSourceFile({ eager: false });

        await expect(result.current.probe()).resolves.toBe(false);

        await waitFor(() => expect(result.current.status).toBe(SourceFileStatus.Unavailable));
    });
});
