// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Classes } from '@blueprintjs/core';
import { AxiosError, HttpStatusCode } from 'axios';
import { QueryClient } from '@tanstack/react-query';
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useStore } from 'jotai';
import { TestProviders } from './helpers/TestProviders';
import getAllButtonsWithText from './helpers/getAllButtonsWithText';
import mockInstanceEmpty from './data/mockInstanceEmpty.json';
import mockProfilerFolderList from './data/mockProfilerFolderList.json';
import mockPerformanceReportFolders from './data/mockPerformanceReportFolders.json';
import { ReportFolder, ReportLocation } from '../src/definitions/Reports';
import { getFolderReportId } from '../src/functions/reportLinks';
import LocalFolderSelector from '../src/components/report-selection/LocalFolderSelector';
import { CONFIRM_DELETE_LABEL, ManagedEntity } from '../src/definitions/ManagedEntity';
import {
    MEMORY_REPORT_DELETED_TOAST_TITLE,
    MEMORY_REPORT_DELETE_FAILED_TOAST_TITLE,
    MEMORY_REPORT_LOAD_FAILED_TOAST_TITLE,
    PERFORMANCE_REPORT_DELETED_TOAST_TITLE,
    PERFORMANCE_REPORT_DELETE_FAILED_TOAST_TITLE,
} from '../src/definitions/notifyActiveReport';
import { ConnectionTestStates } from '../src/definitions/ConnectionStatus';
import { TEST_IDS } from '../src/definitions/TestIds';
import { getDeleteActionLabel } from '../src/functions/managedEntityLabels';
import {
    activePerformanceReportAtom,
    activeProfilerReportAtom,
    isActivatingReportAtom,
    pendingReportLoadsAtom,
    performanceReportLocationAtom,
    profilerReportLocationAtom,
    reportLinksAtom,
} from '../src/store/app';
import { ReportLinkMatchResult } from '../src/definitions/ReportLinks';
import ReportLinkRecorder from '../src/components/ReportLinkRecorder';
import { ReportLinksProbe } from './helpers/ReportLinksProbe';
import { createReportLink, getProbedReportLinks } from './helpers/reportLinkFixtures';
import createMockFile, { MOCK_FOLDER } from './helpers/createMockFile';
import { PendingReportLoadsProbe } from './helpers/PendingReportLoadsProbe';
import { getProbedPendingReportLoads } from './helpers/pendingReportLoads';
import { AtomProviderInitialValues } from './helpers/atomProvider';
import { DroppedSide, getDroppedSides } from './helpers/droppedSides';
import { PERFORMANCE_COMPARISON_REPORT_QUERY_KEY } from '../src/definitions/ReportQueryKeys';
import { ReportKind, ReportLoadFailureReason, ReportSource } from '../src/definitions/EventLogEvent';

const WAIT_FOR_OPTIONS = { timeout: 1000 };
const SELECT_REPORT_TEXT = 'Select a report...';

// The select renders its menu in a portal that can mount before the rows do, so wait for the
// picker's own rows; reading them straight after the portal appears is flaky in CI, and any menu
// item would also match the empty state ("No results.").
const waitForPickerOptions = () => screen.findAllByTestId(TEST_IDS.FOLDER_PICKER_ROW, {}, WAIT_FOR_OPTIONS);

// The picker closes on selection, but its menu stays mounted until the close transition ends, and
// until then each row is a second button carrying the selected report's name.
const waitForPickerClosed = () =>
    waitFor(() => expect(screen.queryAllByTestId(TEST_IDS.FOLDER_PICKER_ROW)).toHaveLength(0), WAIT_FOR_OPTIONS);

// A choice only marks its load as pending; `useReportLoadSettlement` records it once the data
// settles (#2343), so the selector itself must record no `report_loaded`.
const expectPendingLoad = (kind: ReportKind, path: string, source: ReportSource) => {
    expect(getProbedPendingReportLoads()).toEqual({ [kind]: { path, source } });
    expect(recordReportLoaded).not.toHaveBeenCalled();
};

// Data is mutated in the mock of useLocal - eventually this should be set per test as needed
const mockPerfFolderList: ReportFolder[] = [...mockPerformanceReportFolders];

// The folder list is the mocked query's only source of truth, so deleting has to remove from it
// for anything downstream of the delete to be observable.
const {
    mockUpdateInstance,
    mockDeleteProfiler,
    mockDeletePerformance,
    mockProfilerFolders,
    mockUploadLocalFolder,
    mockUploadLocalPerformanceFolder,
    getUploadSizeLimitError,
    recordReportLoaded,
    recordReportLoadFailed,
} = vi.hoisted(() => ({
    mockUpdateInstance: vi.fn(),
    mockDeleteProfiler: vi.fn(),
    mockDeletePerformance: vi.fn(),
    mockProfilerFolders: [] as ReportFolder[],
    mockUploadLocalFolder: vi.fn(),
    mockUploadLocalPerformanceFolder: vi.fn(),
    getUploadSizeLimitError: vi.fn(),
    recordReportLoaded: vi.fn(),
    recordReportLoadFailed: vi.fn(),
}));

vi.mock('../src/hooks/useLocal', async () => {
    const actual = await import('../src/hooks/useLocal');

    return {
        default: () => ({
            ...actual.default(),
            uploadLocalFolder: (...args: unknown[]) => mockUploadLocalFolder(...args),
            uploadLocalPerformanceFolder: (...args: unknown[]) => mockUploadLocalPerformanceFolder(...args),
        }),
    };
});

vi.mock('../src/hooks/useAPI', async () => {
    const actual = await import('../src/hooks/useAPI');

    return {
        ...actual,
        useGetClusterDescription: () => ({ data: null }),
        usePerfFolderList: () => ({ data: mockPerfFolderList }),
        useInstance: () => ({ data: mockInstanceEmpty }),
        useReportFolderList: () => ({ data: mockProfilerFolders }),
        // Settled with no runs, so the recorder records straight away, as before #2069.
        useActiveReportFingerprints: () => ({ data: { profiler: null, performance: null }, isPending: false }),
        updateInstance: (...args: unknown[]) => mockUpdateInstance(...args),
        deleteProfiler: (...args: unknown[]) => mockDeleteProfiler(...args),
        deletePerformance: (...args: unknown[]) => mockDeletePerformance(...args),
    };
});

vi.mock('../src/functions/reportLoadEvents', async (importOriginal) => {
    const { reportLoadEventsSpiesMock } = await import('./helpers/mockReportLoadEvents');

    return reportLoadEventsSpiesMock(importOriginal, recordReportLoaded, recordReportLoadFailed);
});

vi.mock('../src/functions/getUploadSizeLimitError', () => ({ default: getUploadSizeLimitError }));

const serverModeState = vi.hoisted(() => ({ enabled: false }));

vi.mock('../src/functions/getServerConfig', async (importOriginal) => {
    const actual = await importOriginal<typeof import('../src/functions/getServerConfig')>();

    return {
        ...actual,
        default: () => ({ ...actual.default(), SERVER_MODE: serverModeState.enabled }),
    };
});

// Only the recorder harness below reads the match; the selector itself never does. Seeded in
// `beforeEach`: the enum isn't importable yet when `vi.hoisted` runs.
const matchState = vi.hoisted(() => ({
    result: null as ReportLinkMatchResult | null,
}));

vi.mock('../src/hooks/useReportLinkMatch', () => ({ useReportLinkMatch: () => matchState.result }));

const defaultUpdateInstance = (updates: {
    active_report?: { profiler_name?: string | { path: string }; performance_name?: string | { path: string } };
}) => {
    const updatedInstance: Record<string, unknown> = {
        ...mockInstanceEmpty,
        ...updates,
    };

    if (updates.active_report?.profiler_name) {
        const profilerName = updates.active_report.profiler_name;
        const path = typeof profilerName === 'string' ? profilerName : profilerName.path;
        updatedInstance.profiler_path = `/data/local/profiler-reports/${path}`;
    }

    if (updates.active_report?.performance_name) {
        const performanceName = updates.active_report.performance_name;
        const path = typeof performanceName === 'string' ? performanceName : performanceName.path;
        updatedInstance.performance_path = `/data/local/performance-reports/${path}`;
    }

    return Promise.resolve(updatedInstance);
};

afterEach(() => {
    cleanup();
    mockUpdateInstance.mockReset();
    mockUpdateInstance.mockImplementation(defaultUpdateInstance);
});

beforeEach(() => {
    serverModeState.enabled = false;
    matchState.result = ReportLinkMatchResult.LINKED;
    recordReportLoaded.mockClear();
    recordReportLoadFailed.mockClear();
    mockUploadLocalFolder.mockReset();
    mockUploadLocalFolder.mockResolvedValue({ status: 200, data: mockProfilerFolderList[0] });
    mockUploadLocalPerformanceFolder.mockReset();
    mockUploadLocalPerformanceFolder.mockImplementation(() => {
        const uploadedFolder = { path: MOCK_FOLDER, reportName: MOCK_FOLDER };
        if (!mockPerfFolderList.some((folder) => folder.path === MOCK_FOLDER)) {
            mockPerfFolderList.push(uploadedFolder);
        }
        return {
            status: 200,
            data: {
                status: ConnectionTestStates.OK,
                detail: null,
                message: 'success',
            },
        };
    });
    getUploadSizeLimitError.mockReset();
    // Restore both lists in place: the mock factories closed over these array references.
    mockProfilerFolders.splice(0, mockProfilerFolders.length, ...mockProfilerFolderList);
    mockPerfFolderList.splice(0, mockPerfFolderList.length, ...mockPerformanceReportFolders);
    mockDeletePerformance.mockReset();
    mockDeletePerformance.mockImplementation((path: string) => {
        const folderIndex = mockPerfFolderList.findIndex((folder) => folder.path === path);

        if (folderIndex !== -1) {
            mockPerfFolderList.splice(folderIndex, 1);
        }

        return Promise.resolve({ success: true });
    });
    mockDeleteProfiler.mockReset();
    mockDeleteProfiler.mockImplementation((path: string) => {
        const folderIndex = mockProfilerFolders.findIndex((folder) => folder.path === path);

        if (folderIndex !== -1) {
            mockProfilerFolders.splice(folderIndex, 1);
        }

        return Promise.resolve({ success: true });
    });
});

mockUpdateInstance.mockImplementation(defaultUpdateInstance);

it('renders the initial folder selector upload field states', async () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    expect(getAllButtonsWithText(SELECT_REPORT_TEXT)).toHaveLength(2);
    expect(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_UPLOAD)).not.toBeNull();
    expect(screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_UPLOAD)).not.toBeNull();

    getAllButtonsWithText(SELECT_REPORT_TEXT)[0].click();

    await waitForPickerOptions();

    mockProfilerFolderList.forEach((folder: ReportFolder) => {
        expect(screen.getByText(folder.reportName)).not.toBeNull();
        expect(screen.getByText(`/${folder.path}`)).not.toBeNull();
    });
});

it('disables local report selectors and shows a loading spinner while an active report is being confirmed', () => {
    render(
        <TestProviders initialAtomValues={[[isActivatingReportAtom, true]]}>
            <LocalFolderSelector />
        </TestProviders>,
    );

    getAllButtonsWithText(SELECT_REPORT_TEXT).forEach((button) => {
        expect(button).toHaveProperty('disabled', true);
        expect(button.classList.contains(Classes.LOADING)).toBe(true);
    });
});

it('shows a loading spinner while updateInstance is pending then clears it', async () => {
    let resolveUpdate: ((value: unknown) => void) | undefined;
    mockUpdateInstance.mockImplementationOnce(
        () =>
            new Promise((resolve) => {
                resolveUpdate = resolve;
            }),
    );

    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    getAllButtonsWithText(SELECT_REPORT_TEXT)[0].click();
    await waitForPickerOptions();

    const { reportName } = mockProfilerFolderList[0];
    screen.getByText(reportName).click();

    await waitFor(() => {
        getAllButtonsWithText(SELECT_REPORT_TEXT).forEach((button) => {
            expect(button).toHaveProperty('disabled', true);
            expect(button.classList.contains(Classes.LOADING)).toBe(true);
        });
    }, WAIT_FOR_OPTIONS);

    expect(resolveUpdate).toBeDefined();
    resolveUpdate!(mockInstanceEmpty);

    await waitFor(
        () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(reportName),
        WAIT_FOR_OPTIONS,
    );

    await waitFor(() => {
        const activeButton = getAllButtonsWithText(reportName)[0];
        expect(activeButton).toHaveProperty('disabled', false);
        expect(activeButton.classList.contains(Classes.LOADING)).toBe(false);
    }, WAIT_FOR_OPTIONS);
});

it('updates the instance when a profiler report is selected and creates toast message', async () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
            <PendingReportLoadsProbe />
        </TestProviders>,
    );

    getAllButtonsWithText(SELECT_REPORT_TEXT)[0].click();

    await waitForPickerOptions();

    const { reportName } = mockProfilerFolderList[0];

    screen.getByText(reportName).click();

    await waitFor(
        () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(reportName),
        WAIT_FOR_OPTIONS,
    );
    await waitForPickerClosed();

    expect(getAllButtonsWithText(reportName)).toHaveLength(1);
    expect(getAllButtonsWithText(SELECT_REPORT_TEXT)).toHaveLength(1);
    expectPendingLoad(ReportKind.PROFILER, mockProfilerFolderList[0].path, ReportSource.LOCAL_TT_METAL);
});

it('updates the instance when a performance report is selected and creates toast message', async () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
            <PendingReportLoadsProbe />
        </TestProviders>,
    );

    getAllButtonsWithText(SELECT_REPORT_TEXT)[1].click();

    await waitForPickerOptions();

    const { path } = mockPerformanceReportFolders[0];

    screen.getByText(new RegExp(path, 'i')).click();

    await waitFor(
        () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(path),
        WAIT_FOR_OPTIONS,
    );
    await waitForPickerClosed();

    expect(getAllButtonsWithText(path)).toHaveLength(1);
    expect(getAllButtonsWithText(SELECT_REPORT_TEXT)).toHaveLength(1);
    expectPendingLoad(ReportKind.PERFORMANCE, path, ReportSource.LOCAL_TT_METAL);
});

describe('under SERVER_MODE', () => {
    // Hosted listings hold the pre-installed demo folders plus the session's own uploads. Shaped
    // like the shipped n300-llama demo, whose profiler `report_name` doesn't mention "demo".
    const DEMO_PROFILER_FOLDER: ReportFolder = { path: 'demo_n300-llama', reportName: 'n150 llama', isDemo: true };
    const DEMO_PERFORMANCE_FOLDER: ReportFolder = {
        path: 'DEMO_N300-LLAMA',
        reportName: 'DEMO_N300-LLAMA',
        isDemo: true,
    };

    beforeEach(() => {
        serverModeState.enabled = true;
        mockProfilerFolders.unshift(DEMO_PROFILER_FOLDER);
        mockPerfFolderList.unshift(DEMO_PERFORMANCE_FOLDER);
    });

    const selectProfiler = async (reportName: string) => {
        render(
            <TestProviders>
                <LocalFolderSelector />
                <PendingReportLoadsProbe />
            </TestProviders>,
        );

        getAllButtonsWithText(SELECT_REPORT_TEXT)[0].click();
        await waitForPickerOptions();
        screen.getByText(reportName).click();

        await waitFor(
            () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(reportName),
            WAIT_FOR_OPTIONS,
        );
    };

    const selectPerformance = async (path: string) => {
        render(
            <TestProviders>
                <LocalFolderSelector />
                <PendingReportLoadsProbe />
            </TestProviders>,
        );

        getAllButtonsWithText(SELECT_REPORT_TEXT)[1].click();
        await waitForPickerOptions();
        screen.getByText(new RegExp(path, 'i')).click();

        await waitFor(
            () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(path),
            WAIT_FOR_OPTIONS,
        );
    };

    it('records a demo profiler pick as demo', async () => {
        await selectProfiler(DEMO_PROFILER_FOLDER.reportName);

        expectPendingLoad(ReportKind.PROFILER, DEMO_PROFILER_FOLDER.path, ReportSource.DEMO);
    });

    it('records a demo performance pick as demo', async () => {
        await selectPerformance(DEMO_PERFORMANCE_FOLDER.path);

        expectPendingLoad(ReportKind.PERFORMANCE, DEMO_PERFORMANCE_FOLDER.path, ReportSource.DEMO);
    });

    it("records reselecting the session's own profiler upload as upload", async () => {
        await selectProfiler(mockProfilerFolderList[0].reportName);

        expectPendingLoad(ReportKind.PROFILER, mockProfilerFolderList[0].path, ReportSource.UPLOAD);
    });

    it("records reselecting the session's own performance upload as upload", async () => {
        await selectPerformance(mockPerformanceReportFolders[0].path);

        expectPendingLoad(ReportKind.PERFORMANCE, mockPerformanceReportFolders[0].path, ReportSource.UPLOAD);
    });
});

it('records a failed profiler selection without reporting a successful load', async () => {
    mockUpdateInstance.mockRejectedValueOnce(new Error('update failed'));
    render(
        <TestProviders>
            <LocalFolderSelector />
            <PendingReportLoadsProbe />
        </TestProviders>,
    );

    getAllButtonsWithText(SELECT_REPORT_TEXT)[0].click();
    await waitForPickerOptions();
    screen.getByText(mockProfilerFolderList[0].reportName).click();

    await waitFor(
        () => expect(recordReportLoadFailed).toHaveBeenCalledWith(ReportKind.PROFILER, ReportLoadFailureReason.OTHER),
        WAIT_FOR_OPTIONS,
    );
    expect(recordReportLoadFailed).toHaveBeenCalledTimes(1);
    expect(recordReportLoaded).not.toHaveBeenCalled();
    // Nothing left for the settle to record a second outcome against
    expect(getProbedPendingReportLoads()).toEqual({});
    await waitFor(
        () => expect(screen.getByText(MEMORY_REPORT_LOAD_FAILED_TOAST_TITLE)).not.toBeNull(),
        WAIT_FOR_OPTIONS,
    );
    expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain('update failed');
});

it('records a failed performance selection without reporting a successful load', async () => {
    mockUpdateInstance.mockRejectedValueOnce(new Error('update failed'));
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    getAllButtonsWithText(SELECT_REPORT_TEXT)[1].click();
    await waitForPickerOptions();
    screen.getByText(new RegExp(mockPerformanceReportFolders[0].path, 'i')).click();

    await waitFor(
        () =>
            expect(recordReportLoadFailed).toHaveBeenCalledWith(ReportKind.PERFORMANCE, ReportLoadFailureReason.OTHER),
        WAIT_FOR_OPTIONS,
    );
    expect(recordReportLoadFailed).toHaveBeenCalledTimes(1);
    expect(recordReportLoaded).not.toHaveBeenCalled();
});

it('classifies a 404 local profiler activation as missing_file without recording the body', async () => {
    const error = new AxiosError('gone');
    error.status = HttpStatusCode.NotFound;
    error.response = {
        status: HttpStatusCode.NotFound,
        data: { error: 'private response message' },
        statusText: '',
        headers: {},
        config: error.config!,
    };
    mockUpdateInstance.mockRejectedValueOnce(error);
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    getAllButtonsWithText(SELECT_REPORT_TEXT)[0].click();
    await waitForPickerOptions();
    screen.getByText(mockProfilerFolderList[0].reportName).click();

    await waitFor(
        () =>
            expect(recordReportLoadFailed).toHaveBeenCalledWith(
                ReportKind.PROFILER,
                ReportLoadFailureReason.MISSING_FILE,
            ),
        WAIT_FOR_OPTIONS,
    );
    expect(JSON.stringify(recordReportLoadFailed.mock.calls)).not.toContain('private response message');
});

it('handles invalid memory report upload', async () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    const mockDb = createMockFile('wrong.sqlite', 'text/x-sqlite3');
    const mockConfig = createMockFile('nope.json', 'application/json');

    const input = screen.getByTestId(TEST_IDS.LOCAL_PROFILER_UPLOAD);

    fireEvent.change(input, { target: { files: [mockDb, mockConfig] } });

    await waitFor(
        () =>
            expect(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_STATUS).textContent).to.equal(
                'Selected directory does not contain a valid report',
            ),
        WAIT_FOR_OPTIONS,
    );

    expect(getAllButtonsWithText(SELECT_REPORT_TEXT)).toHaveLength(2);
    expect(recordReportLoadFailed).toHaveBeenCalledWith(ReportKind.PROFILER, ReportLoadFailureReason.MISSING_FILE);
    expect(recordReportLoadFailed).toHaveBeenCalledTimes(1);
});

it('does not record cancelling a local file picker as a failed load', () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    fireEvent.change(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_UPLOAD), { target: { files: [] } });
    fireEvent.change(screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_UPLOAD), { target: { files: [] } });

    expect(recordReportLoadFailed).not.toHaveBeenCalled();
});

it('rejects an oversized memory report before uploading it', async () => {
    getUploadSizeLimitError.mockReturnValueOnce('Selected upload exceeds the 1 GiB request limit.');
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    fireEvent.change(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_UPLOAD), {
        target: { files: [createMockFile('db.sqlite', 'text/x-sqlite3')] },
    });

    await waitFor(() =>
        expect(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_STATUS).textContent).to.equal(
            'Selected upload exceeds the 1 GiB request limit.',
        ),
    );
    expect(mockUploadLocalFolder).not.toHaveBeenCalled();
    expect(recordReportLoadFailed).toHaveBeenCalledWith(ReportKind.PROFILER, ReportLoadFailureReason.TOO_LARGE);
});

it('handles valid memory report upload', async () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
            <PendingReportLoadsProbe />
        </TestProviders>,
    );

    const mockDb = createMockFile('db.sqlite', 'text/x-sqlite3');

    const input = screen.getByTestId(TEST_IDS.LOCAL_PROFILER_UPLOAD);

    expect(input.nextElementSibling?.textContent).to.equal('Choose directory...');

    fireEvent.change(input, { target: { files: [mockDb] } });

    await waitFor(
        () =>
            expect(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_STATUS).textContent).to.equal(
                'Files uploaded successfully',
            ),
        WAIT_FOR_OPTIONS,
    );

    await waitFor(() => expect(input.nextElementSibling?.textContent).to.equal('1 files uploaded'), WAIT_FOR_OPTIONS);

    const { reportName } = mockProfilerFolderList[0];
    expect(getAllButtonsWithText(reportName)).toHaveLength(1);
    expect(getAllButtonsWithText(SELECT_REPORT_TEXT)).toHaveLength(1);
    expectPendingLoad(ReportKind.PROFILER, mockProfilerFolderList[0].path, ReportSource.UPLOAD);
});

it('does not record a successful profiler upload when the payload status is failed', async () => {
    mockUploadLocalFolder.mockResolvedValueOnce({
        status: 200,
        data: { status: ConnectionTestStates.FAILED, message: 'Invalid project directory.' },
    });
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    fireEvent.change(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_UPLOAD), {
        target: { files: [createMockFile('db.sqlite', 'text/x-sqlite3')] },
    });

    await waitFor(
        () =>
            expect(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_STATUS).textContent).to.equal(
                'Selected directory does not contain a valid report',
            ),
        WAIT_FOR_OPTIONS,
    );
    expect(recordReportLoadFailed).toHaveBeenCalledWith(ReportKind.PROFILER, ReportLoadFailureReason.MISSING_FILE);
    expect(recordReportLoaded).not.toHaveBeenCalled();
});

it('handles invalid performance report upload', async () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    const mockDb = createMockFile('db.sqlite', 'text/x-sqlite3');
    const mockConfig = createMockFile('config.json', 'application/json');

    const input = screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_UPLOAD);

    fireEvent.change(input, { target: { files: [mockDb, mockConfig] } });

    await waitFor(
        () =>
            expect(screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_STATUS).textContent).to.equal(
                'Selected directory does not contain a valid report',
            ),
        WAIT_FOR_OPTIONS,
    );
    expect(recordReportLoadFailed).toHaveBeenCalledWith(ReportKind.PERFORMANCE, ReportLoadFailureReason.MISSING_FILE);
    expect(recordReportLoadFailed).toHaveBeenCalledTimes(1);
});

it('rejects an oversized performance report before uploading it', async () => {
    getUploadSizeLimitError.mockReturnValueOnce('Selected upload exceeds the 1 GiB request limit.');
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    fireEvent.change(screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_UPLOAD), {
        target: {
            files: [
                createMockFile('ops_perf_results_2025_05_02_01_23_09.csv', 'text/csv'),
                createMockFile('profile_log_device.csv', 'text/csv'),
            ],
        },
    });

    await waitFor(() =>
        expect(screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_STATUS).textContent).to.equal(
            'Selected upload exceeds the 1 GiB request limit.',
        ),
    );
    expect(mockUploadLocalPerformanceFolder).not.toHaveBeenCalled();
    expect(recordReportLoadFailed).toHaveBeenCalledWith(ReportKind.PERFORMANCE, ReportLoadFailureReason.TOO_LARGE);
});

it('handles valid performance report upload', async () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
            <PendingReportLoadsProbe />
        </TestProviders>,
    );

    const mockTracy = createMockFile('tracy_profile_log_host.tracy', 'text/tracy');
    const mockOps = createMockFile('ops_perf_results_2025_05_02_01_23_09.csv', 'text/csv');
    const mockDevice = createMockFile('profile_log_device.csv', 'text/csv');

    const input = screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_UPLOAD);

    expect(input.nextElementSibling?.textContent).to.equal('Choose directory...');

    fireEvent.change(input, { target: { files: [mockTracy, mockOps, mockDevice] } });

    await waitFor(() => expect(input.nextElementSibling?.textContent).to.equal('3 files selected'), WAIT_FOR_OPTIONS);

    await waitFor(
        () =>
            expect(screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_STATUS).textContent).to.equal(
                'Files uploaded successfully',
            ),
        WAIT_FOR_OPTIONS,
    );

    await waitFor(() => expect(input.nextElementSibling?.textContent).to.equal('3 files uploaded'), WAIT_FOR_OPTIONS);

    await waitFor(
        () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(MOCK_FOLDER),
        WAIT_FOR_OPTIONS,
    );

    expect(getAllButtonsWithText(MOCK_FOLDER)).toHaveLength(1);
    expect(getAllButtonsWithText(SELECT_REPORT_TEXT)).toHaveLength(1);
    expectPendingLoad(ReportKind.PERFORMANCE, MOCK_FOLDER, ReportSource.UPLOAD);
});

it('handles valid performance report upload without tracy', async () => {
    render(
        <TestProviders>
            <LocalFolderSelector />
        </TestProviders>,
    );

    const mockOps = createMockFile('ops_perf_results_2025_05_02_01_23_09.csv', 'text/csv');
    const mockDevice = createMockFile('profile_log_device.csv', 'text/csv');

    const input = screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_UPLOAD);

    fireEvent.change(input, { target: { files: [mockOps, mockDevice] } });

    await waitFor(() => expect(input.nextElementSibling?.textContent).to.equal('2 files selected'), WAIT_FOR_OPTIONS);

    await waitFor(
        () =>
            expect(screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_STATUS).textContent).to.equal(
                'Files uploaded successfully',
            ),
        WAIT_FOR_OPTIONS,
    );

    await waitFor(() => expect(input.nextElementSibling?.textContent).to.equal('2 files uploaded'), WAIT_FOR_OPTIONS);

    await waitFor(
        () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(MOCK_FOLDER),
        WAIT_FOR_OPTIONS,
    );
});

/** Link for two folders, keyed the way recording and pruning key them. */
const linkFolders = (profiler: ReportFolder, performance: ReportFolder) =>
    createReportLink(getFolderReportId(profiler)!, getFolderReportId(performance)!);

/** Links for the first memory and performance fixtures, plus one pair touching neither. */
const SEEDED_LINKS = [
    linkFolders(mockProfilerFolderList[0], mockPerformanceReportFolders[1]),
    linkFolders(mockProfilerFolderList[1], mockPerformanceReportFolders[0]),
    linkFolders(mockProfilerFolderList[2], mockPerformanceReportFolders[2]),
];

function renderWithLinks() {
    return render(
        <TestProviders initialAtomValues={[[reportLinksAtom, SEEDED_LINKS]]}>
            <LocalFolderSelector />
            <ReportLinksProbe />
        </TestProviders>,
    );
}

/** The first memory and performance fixtures active, which is exactly `SEEDED_LINKS[0]`'s pair. */
const ACTIVE_PROFILER = mockProfilerFolderList[0];
const ACTIVE_PERFORMANCE = mockPerformanceReportFolders[1];

/**
 * Selector plus the always-mounted recorder over the active pair. Returns a fresh element per
 * call, since `rerender` with the same one lets React skip the recorder.
 */
const activePairTree = () => (
    <TestProviders
        initialAtomValues={[
            [reportLinksAtom, SEEDED_LINKS],
            [activeProfilerReportAtom, ACTIVE_PROFILER],
            [activePerformanceReportAtom, ACTIVE_PERFORMANCE],
            [profilerReportLocationAtom, ReportLocation.LOCAL],
            [performanceReportLocationAtom, ReportLocation.LOCAL],
        ]}
    >
        <LocalFolderSelector />
        <ReportLinkRecorder />
        <ReportLinksProbe />
    </TestProviders>
);

/**
 * Text of each open picker row. Scoped to the rows because a delete toast stays on screen with
 * the report name in it, so an unscoped query would match it and hide a row's disappearance.
 */
const getPickerRowTexts = () => screen.getAllByTestId(TEST_IDS.FOLDER_PICKER_ROW).map((row) => row.textContent);

async function openPicker(select: HTMLElement) {
    select.click();
    await waitForPickerOptions();
}

/** Deletes the named report from an open picker through the confirmation dialog. */
async function confirmDeleteInOpenPicker(folder: ReportFolder) {
    fireEvent.click(screen.getByLabelText(getDeleteActionLabel(ManagedEntity.REPORT, folder.reportName)));
    await waitFor(() => expect(document.querySelector('[role="alertdialog"]')).not.toBe(null), WAIT_FOR_OPTIONS);
    fireEvent.click(screen.getByRole('button', { name: CONFIRM_DELETE_LABEL }));
}

it('deletes memory report and updates state', async () => {
    renderWithLinks();
    const deletedFolder = mockProfilerFolderList[0];
    const profilerSelect = getAllButtonsWithText(SELECT_REPORT_TEXT)[0];

    await openPicker(profilerSelect);
    mockProfilerFolderList.forEach((folder: ReportFolder) => {
        expect(screen.getByText(folder.reportName)).not.toBeNull();
        expect(screen.getByText(`/${folder.path}`)).not.toBeNull();
    });

    await confirmDeleteInOpenPicker(deletedFolder);

    await waitFor(
        () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(deletedFolder.reportName),
        WAIT_FOR_OPTIONS,
    );

    expect(screen.getByText(MEMORY_REPORT_DELETED_TOAST_TITLE)).not.toBeNull();
    expect(mockDeleteProfiler).toHaveBeenCalledTimes(1);
    expect(mockDeleteProfiler).toHaveBeenCalledWith(deletedFolder.path);
    expect(getAllButtonsWithText(SELECT_REPORT_TEXT)).toHaveLength(2);
    expect(getProbedReportLinks()).toEqual([SEEDED_LINKS[1], SEEDED_LINKS[2]]);

    await openPicker(profilerSelect);

    const menuRows = getPickerRowTexts();

    expect(menuRows).toHaveLength(mockProfilerFolderList.length - 1);
    expect(menuRows.some((row) => row?.includes(`/${deletedFolder.path}`))).toBe(false);

    mockProfilerFolders.forEach((folder) => {
        expect(menuRows.some((row) => row?.includes(`/${folder.path}`) && row?.includes(folder.reportName))).toBe(true);
    });
});

it('deletes performance report and updates state', async () => {
    renderWithLinks();
    const deletedFolder = mockPerfFolderList[0];
    const performanceSelect = getAllButtonsWithText(SELECT_REPORT_TEXT)[1];

    await openPicker(performanceSelect);

    await confirmDeleteInOpenPicker(deletedFolder);

    await waitFor(
        () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(deletedFolder.reportName),
        WAIT_FOR_OPTIONS,
    );

    expect(screen.getByText(PERFORMANCE_REPORT_DELETED_TOAST_TITLE)).not.toBeNull();
    expect(mockDeletePerformance).toHaveBeenCalledTimes(1);
    expect(mockDeletePerformance).toHaveBeenCalledWith(deletedFolder.path);
    expect(getProbedReportLinks()).toEqual([SEEDED_LINKS[0], SEEDED_LINKS[2]]);

    await openPicker(performanceSelect);

    const menuRows = getPickerRowTexts();

    expect(menuRows).toHaveLength(mockPerformanceReportFolders.length - 1);
    expect(menuRows.some((row) => row?.includes(`/${deletedFolder.path}`))).toBe(false);
});

// Recording keys a synced folder by its syncedName, so the delete has to prune under that id
// rather than the local path's basename or the badge outlives the report.
it('prunes links for a synced folder under its syncedName', async () => {
    const syncedFolder = { path: 'local-copy-of-run', reportName: 'synced_run', syncedName: 'remote-run' };
    mockProfilerFolders.push(syncedFolder);

    const syncedLink = linkFolders(syncedFolder, mockPerformanceReportFolders[0]);

    render(
        <TestProviders initialAtomValues={[[reportLinksAtom, [syncedLink, SEEDED_LINKS[2]]]]}>
            <LocalFolderSelector />
            <ReportLinksProbe />
        </TestProviders>,
    );

    await openPicker(getAllButtonsWithText(SELECT_REPORT_TEXT)[0]);
    await confirmDeleteInOpenPicker(syncedFolder);

    await waitFor(() => expect(mockDeleteProfiler).toHaveBeenCalledWith(syncedFolder.path), WAIT_FOR_OPTIONS);
    await waitFor(() => expect(getProbedReportLinks()).toEqual([SEEDED_LINKS[2]]), WAIT_FOR_OPTIONS);
});

// End to end: the recorder is always mounted and keeps reporting LINKED for the active pair,
// yet the prune survives deleting that report. That the recorder ignores `reportLinksAtom`
// itself is pinned deterministically in usePersistReportLinks.spec.
it('does not re-record the pair when the active, linked memory report is deleted', async () => {
    const deletedFolder = ACTIVE_PROFILER;

    render(activePairTree());

    // SEEDED_LINKS[0] is the active pair. Seeing it again refreshes it and moves it last
    // rather than adding a second entry.
    expect(getProbedReportLinks()).toEqual([
        SEEDED_LINKS[1],
        SEEDED_LINKS[2],
        expect.objectContaining({
            profilerId: SEEDED_LINKS[0].profilerId,
            performanceId: SEEDED_LINKS[0].performanceId,
        }),
    ]);

    await openPicker(getAllButtonsWithText(deletedFolder.reportName)[0]);
    await confirmDeleteInOpenPicker(deletedFolder);

    await waitFor(() => expect(getAllButtonsWithText(SELECT_REPORT_TEXT).length).toBeGreaterThan(0), WAIT_FOR_OPTIONS);

    expect(getProbedReportLinks()).toEqual([SEEDED_LINKS[1], SEEDED_LINKS[2]]);
});

// The prune and clearing the active report land together, so a comparison that settles while
// the folder list refreshes finds no active pair to record. Each side has its own `isActive`
// and `clearActive`, so both are covered.
it.each([
    ['memory', ACTIVE_PROFILER],
    ['performance', ACTIVE_PERFORMANCE],
])(
    'does not re-record a pair whose comparison settles while the deleted %s report refreshes',
    async (_, deletedFolder) => {
        let finishRefresh = () => {};
        const invalidateQueries = vi.spyOn(QueryClient.prototype, 'invalidateQueries').mockImplementation(
            () =>
                new Promise<void>((resolve) => {
                    finishRefresh = resolve;
                }),
        );

        matchState.result = ReportLinkMatchResult.PENDING;

        try {
            const { rerender } = render(activePairTree());

            await openPicker(getAllButtonsWithText(deletedFolder.reportName)[0]);
            await confirmDeleteInOpenPicker(deletedFolder);
            await waitFor(() => expect(invalidateQueries).toHaveBeenCalled(), WAIT_FOR_OPTIONS);

            // Mid-refresh: the comparison settles and the recorder re-renders against it.
            matchState.result = ReportLinkMatchResult.LINKED;
            rerender(activePairTree());
            expect(getProbedReportLinks()).toEqual([SEEDED_LINKS[1], SEEDED_LINKS[2]]);

            await act(() => {
                finishRefresh();
                return Promise.resolve();
            });

            expect(getProbedReportLinks()).toEqual([SEEDED_LINKS[1], SEEDED_LINKS[2]]);
        } finally {
            invalidateQueries.mockRestore();
        }
    },
);

// A stand-in for whatever the server puts in the 403's `error` field, not a copy of it — the
// backend's exact wording is pinned where it is defined (test_report_deletion.py asserts against
// the imported constant). What these tests pin is the plumbing: server `error` reaches the toast.
const SERVER_ERROR_DETAIL = 'Reports in the TT-Metal tree are not managed here';

/** Shaped like the AxiosError a refused DELETE actually rejects with, which is the branch of
 *  getResponseError the handlers depend on — a bare Error takes a different path. */
const refusedDelete = () => ({
    isAxiosError: true,
    response: { status: HttpStatusCode.Forbidden, data: { error: SERVER_ERROR_DETAIL } },
});

/** Opens the picker, deletes the named report through the confirmation, and waits for the error toast. */
async function confirmFailedDeleteOf(select: HTMLElement, folder: ReportFolder) {
    await openPicker(select);
    await confirmDeleteInOpenPicker(folder);

    // The failure is what the user sees — without this the delete is silent.
    await waitFor(
        () => expect(screen.getByTestId(TEST_IDS.TOAST_FILENAME).textContent).to.contain(SERVER_ERROR_DETAIL),
        WAIT_FOR_OPTIONS,
    );
}

it('surfaces an error toast and keeps the report when the memory delete fails', async () => {
    mockDeleteProfiler.mockRejectedValueOnce(refusedDelete());

    renderWithLinks();
    const deletedFolder = mockProfilerFolderList[0];
    const profilerSelect = getAllButtonsWithText(SELECT_REPORT_TEXT)[0];

    await confirmFailedDeleteOf(profilerSelect, deletedFolder);

    expect(screen.getByText(MEMORY_REPORT_DELETE_FAILED_TOAST_TITLE)).not.toBeNull();
    expect(getProbedReportLinks()).toEqual(SEEDED_LINKS);

    await openPicker(profilerSelect);

    const menuRows = getPickerRowTexts();

    expect(menuRows).toHaveLength(mockProfilerFolderList.length);
    expect(menuRows.some((row) => row?.includes(`/${deletedFolder.path}`))).toBe(true);
});

it('surfaces an error toast and keeps the report when the performance delete fails', async () => {
    mockDeletePerformance.mockRejectedValueOnce(refusedDelete());

    renderWithLinks();
    const deletedFolder = mockPerfFolderList[0];
    const performanceSelect = getAllButtonsWithText(SELECT_REPORT_TEXT)[1];

    await confirmFailedDeleteOf(performanceSelect, deletedFolder);

    expect(screen.getByText(PERFORMANCE_REPORT_DELETE_FAILED_TOAST_TITLE)).not.toBeNull();
    expect(getProbedReportLinks()).toEqual(SEEDED_LINKS);
    expect(mockDeletePerformance).toHaveBeenCalledWith(deletedFolder.path);

    await openPicker(performanceSelect);

    const menuRows = getPickerRowTexts();

    expect(menuRows).toHaveLength(mockPerformanceReportFolders.length);
    expect(menuRows.some((row) => row?.includes(`/${deletedFolder.path}`))).toBe(true);
});

// A report's cached queries go only when another report of the same kind replaces it (#2458).
describe('report caches', () => {
    // `pendingAtDrop` is which kinds were already marked pending when the drop ran.
    let drops: { sides: DroppedSide[]; pendingAtDrop: string[] }[] = [];
    // Whether each drop took a loaded comparison report with it.
    let comparisonDrops: boolean[] = [];
    // The sides each reset asked again for in place, and whether it took the uploaded folder's comparison.
    let refreshes: { sides: DroppedSide[]; uploadedComparison: boolean }[] = [];
    // Read inside the drop, so the order is what the handler did rather than what has rendered.
    let selectorStore: ReturnType<typeof useStore> | undefined;

    const SelectorStoreProbe = () => {
        selectorStore = useStore();
        return null;
    };

    const COMPARISON_QUERY = { queryKey: [PERFORMANCE_COMPARISON_REPORT_QUERY_KEY, 'instance', 'local', null, 'b'] };
    const comparisonQuery = (location: ReportLocation, name: string) => ({
        queryKey: [PERFORMANCE_COMPARISON_REPORT_QUERY_KEY, 'instance', location, '/reports', name],
    });

    beforeEach(() => {
        drops = [];
        comparisonDrops = [];
        refreshes = [];
        selectorStore = undefined;
        vi.spyOn(QueryClient.prototype, 'clear');
        vi.spyOn(QueryClient.prototype, 'removeQueries').mockImplementation(function record(filters) {
            drops.push({
                sides: getDroppedSides(filters),
                pendingAtDrop: Object.keys(selectorStore?.get(pendingReportLoadsAtom) ?? {}),
            });
            comparisonDrops.push(
                !!(filters?.predicate as ((query: unknown) => boolean) | undefined)?.(COMPARISON_QUERY),
            );
        });
        vi.spyOn(QueryClient.prototype, 'resetQueries').mockImplementation(function record(filters) {
            const predicate = filters?.predicate as ((query: unknown) => boolean) | undefined;

            refreshes.push({
                sides: getDroppedSides(filters),
                uploadedComparison: !!predicate?.(comparisonQuery(ReportLocation.LOCAL, MOCK_FOLDER)),
            });
            // A remote namesake's files are elsewhere, and another local comparison's untouched.
            expect(predicate?.(comparisonQuery(ReportLocation.REMOTE, MOCK_FOLDER))).toBeFalsy();
            expect(predicate?.(comparisonQuery(ReportLocation.LOCAL, 'another-report'))).toBeFalsy();
            return Promise.resolve();
        });
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    const renderSelector = (initialAtomValues: AtomProviderInitialValues = []) =>
        render(
            <TestProviders initialAtomValues={initialAtomValues}>
                <LocalFolderSelector />
                <PendingReportLoadsProbe />
                <SelectorStoreProbe />
            </TestProviders>,
        );

    const uploadMemoryReport = () =>
        fireEvent.change(screen.getByTestId(TEST_IDS.LOCAL_PROFILER_UPLOAD), {
            target: { files: [createMockFile('db.sqlite', 'text/x-sqlite3')] },
        });

    const uploadPerformanceReport = () =>
        fireEvent.change(screen.getByTestId(TEST_IDS.LOCAL_PERFORMANCE_UPLOAD), {
            target: {
                files: [
                    createMockFile('ops_perf_results_2025_05_02_01_23_09.csv', 'text/csv'),
                    createMockFile('profile_log_device.csv', 'text/csv'),
                ],
            },
        });

    const refreshedSides = () => refreshes.flatMap(({ sides }) => (sides.length ? [sides] : []));

    const expectNothingDropped = () => {
        expect(drops).toEqual([]);
        expect(refreshedSides()).toEqual([]);
        expect(QueryClient.prototype.clear).not.toHaveBeenCalled();
    };

    it.each([
        [
            'a failed status',
            () =>
                mockUploadLocalFolder.mockResolvedValueOnce({
                    status: 200,
                    data: { status: ConnectionTestStates.FAILED },
                }),
        ],
        ['a thrown error', () => mockUploadLocalFolder.mockRejectedValueOnce(new Error('upload failed'))],
    ])('keeps the active reports cached when a memory upload ends in %s', async (_label, arrange) => {
        arrange();
        renderSelector();

        uploadMemoryReport();

        await waitFor(() => expect(recordReportLoadFailed).toHaveBeenCalled(), WAIT_FOR_OPTIONS);
        expectNothingDropped();
    });

    it.each([
        [
            'a failed status',
            () =>
                mockUploadLocalPerformanceFolder.mockImplementationOnce(() => ({
                    status: 200,
                    data: { status: ConnectionTestStates.FAILED },
                })),
        ],
        [
            'a thrown error',
            () => mockUploadLocalPerformanceFolder.mockImplementationOnce(() => Promise.reject(new Error('failed'))),
        ],
    ])('keeps the active reports cached when a performance upload ends in %s', async (_label, arrange) => {
        arrange();
        renderSelector();

        uploadPerformanceReport();

        await waitFor(() => expect(recordReportLoadFailed).toHaveBeenCalled(), WAIT_FOR_OPTIONS);
        expectNothingDropped();
    });

    // An upload lands under its folder name locally, so one into the active report's folder may
    // have replaced some of its files before it failed.
    const FAILED_UPLOADS = [
        {
            label: 'memory',
            atoms: [activeProfilerReportAtom, profilerReportLocationAtom] as const,
            fail: () => mockUploadLocalFolder.mockRejectedValueOnce(new Error('upload failed')),
            upload: () => uploadMemoryReport(),
            sides: ['memory'],
        },
        {
            label: 'performance',
            atoms: [activePerformanceReportAtom, performanceReportLocationAtom] as const,
            fail: () =>
                mockUploadLocalPerformanceFolder.mockImplementationOnce(() => Promise.reject(new Error('failed'))),
            upload: () => uploadPerformanceReport(),
            sides: ['performance'],
        },
    ];

    it.each(FAILED_UPLOADS)(
        'asks again for the active $label report when an upload into its folder fails',
        async ({ atoms: [activeAtom, locationAtom], fail, upload, sides }) => {
            fail();
            renderSelector([
                [activeAtom, { path: MOCK_FOLDER, reportName: MOCK_FOLDER }],
                [locationAtom, ReportLocation.LOCAL],
            ]);

            upload();

            await waitFor(() => expect(recordReportLoadFailed).toHaveBeenCalled(), WAIT_FOR_OPTIONS);
            // Asked again in place rather than dropped: the report stays active, so no key
            // changes, and a removed query would leave its mounted readers on the old rows.
            expect(drops).toEqual([]);
            expect(refreshedSides()).toEqual([sides]);
        },
    );

    // The report at stake is the one active when the upload fails, not when it started.
    describe.each(FAILED_UPLOADS)('a $label report chosen while an upload runs', ({ label, atoms, upload, sides }) => {
        const [activeAtom, locationAtom] = atoms;
        let store: ReturnType<typeof useStore> | undefined;
        let failUpload: () => void = () => {};

        const StoreProbe = () => {
            store = useStore();
            return null;
        };

        beforeEach(() => {
            const pending = new Promise((_resolve, reject) => {
                failUpload = () => reject(new Error('upload failed'));
            });
            (label === 'memory' ? mockUploadLocalFolder : mockUploadLocalPerformanceFolder).mockReturnValueOnce(
                pending,
            );
        });

        const runUpload = async (initialAtomValues: AtomProviderInitialValues, chosen: ReportFolder) => {
            render(
                <TestProviders initialAtomValues={initialAtomValues}>
                    <LocalFolderSelector />
                    <StoreProbe />
                </TestProviders>,
            );
            upload();
            act(() => {
                store!.set(activeAtom, chosen);
                store!.set(locationAtom, ReportLocation.LOCAL);
            });
            failUpload();
            await waitFor(() => expect(recordReportLoadFailed).toHaveBeenCalled(), WAIT_FOR_OPTIONS);
        };

        it('asks again for it when the upload into its folder fails', async () => {
            await runUpload([], { path: MOCK_FOLDER, reportName: MOCK_FOLDER });

            expect(drops).toEqual([]);
            expect(refreshedSides()).toEqual([sides]);
        });

        it('keeps it when the upload into the folder it replaced fails', async () => {
            await runUpload(
                [
                    [activeAtom, { path: MOCK_FOLDER, reportName: MOCK_FOLDER }],
                    [locationAtom, ReportLocation.LOCAL],
                ],
                { path: 'another-report', reportName: 'another-report' },
            );

            expectNothingDropped();
        });
    });

    // The remote copy lives in another folder, which the upload cannot have touched.
    it.each(FAILED_UPLOADS)(
        'keeps a remote $label report of the same name cached when an upload fails',
        async ({ atoms: [activeAtom, locationAtom], fail, upload }) => {
            fail();
            renderSelector([
                [activeAtom, { path: MOCK_FOLDER, reportName: MOCK_FOLDER }],
                [locationAtom, ReportLocation.REMOTE],
            ]);

            upload();

            await waitFor(() => expect(recordReportLoadFailed).toHaveBeenCalled(), WAIT_FOR_OPTIONS);
            expectNothingDropped();
        },
    );

    // Marking a memory report pending refetches its mounted reads; a drop after would ask twice.
    it.each([
        ['a new report', []],
        [
            'the active report again',
            [
                [activeProfilerReportAtom, mockProfilerFolderList[0]],
                [profilerReportLocationAtom, ReportLocation.LOCAL],
            ],
        ],
    ] as [string, AtomProviderInitialValues][])(
        'drops only the memory report on a memory upload of %s, before marking it pending',
        async (_label, initialAtomValues) => {
            renderSelector(initialAtomValues);

            uploadMemoryReport();

            await waitFor(
                () => expect(getProbedPendingReportLoads()[ReportKind.PROFILER]).toBeDefined(),
                WAIT_FOR_OPTIONS,
            );
            expect(drops).toEqual([{ sides: ['memory'], pendingAtDrop: [] }]);
            expect(QueryClient.prototype.clear).not.toHaveBeenCalled();
        },
    );

    it('drops only the performance report on a performance upload, before marking it pending', async () => {
        renderSelector();

        uploadPerformanceReport();

        await waitFor(
            () => expect(getProbedPendingReportLoads()[ReportKind.PERFORMANCE]).toBeDefined(),
            WAIT_FOR_OPTIONS,
        );
        expect(drops).toEqual([{ sides: ['performance'], pendingAtDrop: [] }]);
        expect(QueryClient.prototype.clear).not.toHaveBeenCalled();
    });

    it('drops only the memory report when another memory report is chosen', async () => {
        renderSelector();

        getAllButtonsWithText(SELECT_REPORT_TEXT)[0].click();
        await waitForPickerOptions();
        screen.getByText(mockProfilerFolderList[0].reportName).click();

        await waitFor(() => expect(getProbedPendingReportLoads()[ReportKind.PROFILER]).toBeDefined(), WAIT_FOR_OPTIONS);
        expect(drops.map(({ sides }) => sides)).toEqual([['memory']]);
    });

    it('drops only the performance report when another performance report is chosen', async () => {
        renderSelector();

        getAllButtonsWithText(SELECT_REPORT_TEXT)[1].click();
        await waitForPickerOptions();
        screen.getByText(new RegExp(mockPerformanceReportFolders[0].path, 'i')).click();

        await waitFor(
            () => expect(getProbedPendingReportLoads()[ReportKind.PERFORMANCE]).toBeDefined(),
            WAIT_FOR_OPTIONS,
        );
        expect(drops.map(({ sides }) => sides)).toEqual([['performance']]);
        // A list pick changes no folder's files, so the loaded comparisons still hold (#2458).
        expect(comparisonDrops).toEqual([false]);
    });

    // A failed upload under a comparison's name may have replaced some of its files, and no key moves.
    it("asks again for a local comparison of the folder's name when a performance upload fails", async () => {
        mockUploadLocalPerformanceFolder.mockImplementationOnce(() => Promise.reject(new Error('failed')));
        renderSelector([
            [activePerformanceReportAtom, { path: 'another-report', reportName: 'another-report' }],
            [performanceReportLocationAtom, ReportLocation.LOCAL],
        ]);

        uploadPerformanceReport();

        await waitFor(() => expect(recordReportLoadFailed).toHaveBeenCalled(), WAIT_FOR_OPTIONS);
        expect(drops).toEqual([]);
        // The active report is another folder, so only the comparison is asked for again.
        expect(refreshes).toEqual([{ sides: [], uploadedComparison: true }]);
    });

    it('leaves the comparisons alone when a memory upload fails', async () => {
        mockUploadLocalFolder.mockRejectedValueOnce(new Error('upload failed'));
        renderSelector();

        uploadMemoryReport();

        await waitFor(() => expect(recordReportLoadFailed).toHaveBeenCalled(), WAIT_FOR_OPTIONS);
        expect(refreshes.some(({ uploadedComparison }) => uploadedComparison)).toBe(false);
    });

    it('drops the comparisons with the performance report on an upload, which may have replaced them', async () => {
        renderSelector();

        uploadPerformanceReport();

        await waitFor(
            () => expect(getProbedPendingReportLoads()[ReportKind.PERFORMANCE]).toBeDefined(),
            WAIT_FOR_OPTIONS,
        );
        expect(comparisonDrops).toEqual([true]);
    });

    // Each side checks on its own, so each gets its own case.
    const SIDES = [
        {
            label: 'memory',
            kind: ReportKind.PROFILER,
            folder: mockProfilerFolderList[0],
            activeAtom: activeProfilerReportAtom,
            locationAtom: profilerReportLocationAtom,
            pickerIndex: 0,
            option: (folder: ReportFolder) => screen.getAllByText(folder.reportName).at(-1)!,
            sides: ['memory'],
        },
        {
            label: 'performance',
            kind: ReportKind.PERFORMANCE,
            folder: mockPerformanceReportFolders[0],
            activeAtom: activePerformanceReportAtom,
            locationAtom: performanceReportLocationAtom,
            pickerIndex: 1,
            option: (folder: ReportFolder) => screen.getAllByText(new RegExp(folder.path, 'i')).at(-1)!,
            sides: ['performance'],
        },
    ] as const;

    it.each(SIDES)('keeps the active $label report cached when it is chosen again', async (side) => {
        renderSelector([
            [side.activeAtom, side.folder],
            [side.locationAtom, ReportLocation.LOCAL],
        ]);

        getAllButtonsWithText(side.folder.reportName)[0].click();
        await waitForPickerOptions();
        side.option(side.folder).click();

        await waitFor(() => expect(getProbedPendingReportLoads()[side.kind]).toBeDefined(), WAIT_FOR_OPTIONS);
        expect(drops).toEqual([]);
    });

    // Memory keys are by path alone, so keeping the remote copy's entries would serve them for the local one.
    it.each(SIDES)('drops the $label report when the same path is active from the remote location', async (side) => {
        renderSelector([
            [side.activeAtom, side.folder],
            [side.locationAtom, ReportLocation.REMOTE],
        ]);

        // The local picker shows no choice while the active report is the remote one.
        getAllButtonsWithText(SELECT_REPORT_TEXT)[side.pickerIndex].click();
        await waitForPickerOptions();
        side.option(side.folder).click();

        await waitFor(() => expect(getProbedPendingReportLoads()[side.kind]).toBeDefined(), WAIT_FOR_OPTIONS);
        expect(drops.map(({ sides }) => sides)).toEqual([side.sides]);
    });

    it.each(SIDES)('keeps the active reports cached when choosing a $label report fails', async (side) => {
        mockUpdateInstance.mockRejectedValueOnce(new Error('update failed'));
        renderSelector();

        getAllButtonsWithText(SELECT_REPORT_TEXT)[side.pickerIndex].click();
        await waitForPickerOptions();
        side.option(side.folder).click();

        await waitFor(() => expect(recordReportLoadFailed).toHaveBeenCalled(), WAIT_FOR_OPTIONS);
        expectNothingDropped();
    });

    it.each(SIDES)('drops the $label report when the active one is deleted', async (side) => {
        renderSelector([
            [side.activeAtom, side.folder],
            [side.locationAtom, ReportLocation.LOCAL],
        ]);

        await openPicker(getAllButtonsWithText(side.folder.reportName)[0]);
        await confirmDeleteInOpenPicker(side.folder);

        await waitFor(() => expect(drops.map(({ sides }) => sides)).toEqual([side.sides]), WAIT_FOR_OPTIONS);
    });
});
