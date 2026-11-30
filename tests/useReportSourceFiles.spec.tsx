// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { act, renderHook, waitFor } from '@testing-library/react';
import type { ReactNode } from 'react';
import { useSetAtom } from 'jotai';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import Endpoints from '../src/definitions/Endpoints';
import { ReportFolder } from '../src/definitions/Reports';
import { useReportSourceFiles } from '../src/hooks/useAPI';
import axiosInstance from '../src/libs/axiosInstance';
import { activeProfilerReportAtom } from '../src/store/app';
import { AtomProvider } from './helpers/atomProvider';
import { PROFILER_REPORT } from './helpers/reportLinkFixtures';

vi.mock('../src/libs/axiosInstance', () => ({
    default: {
        get: vi.fn(),
    },
    getOrCreateInstanceId: () => 'test-instance',
}));

const OTHER_PROFILER_REPORT: ReportFolder = {
    path: '/data/local/profiler-reports/mem-other',
    reportName: 'mem-other',
};

const useSourceFilesWithSetter = () => ({
    sourceFiles: useReportSourceFiles(),
    setActiveProfilerReport: useSetAtom(activeProfilerReportAtom),
});

const renderWithProfilerReport = (profiler: ReportFolder | null) =>
    renderHook(useSourceFilesWithSetter, {
        wrapper: ({ children }: { children: ReactNode }) => (
            <QueryClientProvider client={new QueryClient()}>
                <AtomProvider initialValues={[[activeProfilerReportAtom, profiler]]}>{children}</AtomProvider>
            </QueryClientProvider>
        ),
    });

beforeEach(() => {
    vi.clearAllMocks();
    vi.mocked(axiosInstance.get).mockResolvedValue({
        data: [
            { id: 1, path: '/a.py', aliases: ['/link/a.py'] },
            { id: 2, path: '/b.py' },
        ],
    });
});

describe('useReportSourceFiles', () => {
    it("reads the report's source files into their ids, and ids by stored path and alias", async () => {
        const { result } = renderWithProfilerReport(PROFILER_REPORT);

        await waitFor(() => expect(result.current.sourceFiles.data).toBeDefined());

        expect(axiosInstance.get).toHaveBeenCalledWith(Endpoints.SOURCE_FILES, undefined);
        expect(result.current.sourceFiles.data).toEqual({
            ids: new Set([1, 2]),
            idsByPath: new Map([
                ['/link/a.py', 1],
                ['/a.py', 1],
                ['/b.py', 2],
            ]),
            storedPaths: new Set(['/a.py', '/b.py']),
        });
    });

    it('leaves out a path two ids share, so the frame reads by its exact path', async () => {
        // Validation trims stored paths, so two rows can arrive with the same one
        vi.mocked(axiosInstance.get).mockResolvedValue({
            data: [
                { id: 1, path: '/proj/a.py', aliases: [] },
                { id: 2, path: '/proj/a.py', aliases: ['/link/a.py'] },
                { id: 3, path: '/proj/c.py', aliases: ['/link/a.py'] },
            ],
        });
        const { result } = renderWithProfilerReport(PROFILER_REPORT);

        await waitFor(() => expect(result.current.sourceFiles.data).toBeDefined());

        expect(result.current.sourceFiles.data?.idsByPath).toEqual(new Map([['/proj/c.py', 3]]));
        // Still stored, so a frame naming it links and reads by that exact path
        expect(result.current.sourceFiles.data?.storedPaths).toEqual(new Set(['/proj/a.py', '/proj/c.py']));
    });

    it('keeps a stored path for its own file when an alias of another file names it', async () => {
        vi.mocked(axiosInstance.get).mockResolvedValue({
            data: [
                { id: 1, path: '/proj/a.py', aliases: ['/proj/b.py'] },
                { id: 2, path: '/proj/b.py', aliases: [] },
            ],
        });
        const { result } = renderWithProfilerReport(PROFILER_REPORT);

        await waitFor(() => expect(result.current.sourceFiles.data).toBeDefined());

        expect(result.current.sourceFiles.data?.idsByPath.get('/proj/b.py')).toBe(2);
    });

    it('asks nothing while no memory report is open', () => {
        renderWithProfilerReport(null);

        expect(axiosInstance.get).not.toHaveBeenCalled();
    });

    it('reads them again for another memory report', async () => {
        const { result } = renderWithProfilerReport(PROFILER_REPORT);
        await waitFor(() => expect(result.current.sourceFiles.data).toBeDefined());

        act(() => result.current.setActiveProfilerReport(OTHER_PROFILER_REPORT));

        await waitFor(() => expect(axiosInstance.get).toHaveBeenCalledTimes(2));
    });
});
