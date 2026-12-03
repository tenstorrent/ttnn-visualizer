// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { cleanup, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { afterEach, expect, it, vi } from 'vitest';
import { activePerformanceReportAtom } from '../src/store/app';
import { FETCH_REMOTE_FOLDERS_LABEL } from '../src/definitions/RemoteConnection';
import { TEST_IDS } from '../src/definitions/TestIds';
import Home from '../src/routes/Home';
import Performance from '../src/routes/Performance';
import mockPerformanceReport from './data/mockPerformanceReport.json';
import mockPerformanceReportFolders from './data/mockPerformanceReportFolders.json';
import mockDeviceMeta from './data/mockDeviceMeta.json';
import mockInstance from './data/mockInstance.json';
import mockProfilerFolderList from './data/mockProfilerFolderList.json';
import { TestProviders } from './helpers/TestProviders';
import getButtonWithText from './helpers/getButtonWithText';

// Scrub the markup after each test
afterEach(cleanup);

vi.mock('../src/hooks/useAPI.tsx', () => ({
    useGetClusterDescription: () => ({ data: null }),
    usePerformanceReport: () => ({ data: mockPerformanceReport }),
    usePerformanceComparisonReport: () => ({ data: null }),
    usePerfMeta: () => ({ data: mockDeviceMeta }),
    usePerfMetas: () => [],
    usePerfFolderList: () => ({ data: mockPerformanceReportFolders }),
    usePerfComparisonCandidates: () => ({ data: { directory: '/reports', reports: mockPerformanceReportFolders } }),
    usePerformanceRange: () => null,
    useInstance: () => ({ data: mockInstance }),
    useOpToPerfIdFiltered: () => [],
    useOpToPerfIdForPerfTable: () => [],
    useL1PressureByOperation: () => ({ status: 'unavailable', data: null }),
    useOperationSummaries: () => ({ data: [] }),
    useAllocationFailureDetails: () => ({ data: undefined }),
    useDramFallbackMap: () => ({ data: undefined }),
    useOperationDetailQuery: () => ({ data: undefined }),
    useReportFolderList: () => ({ data: mockProfilerFolderList }),
    useGetNPEManifest: () => ({ data: null }),
    useReportMetadata: () => ({ data: undefined, error: undefined }),
    useActiveReportFingerprints: () => ({ data: undefined, isPending: true }),
}));

vi.mock('../src/functions/getServerConfig.ts', () => ({
    default: vi.fn(() => ({ SERVER_MODE: true, BASE_PATH: '/' })),
}));

it('Disable remote sync in Home route', () => {
    render(
        <TestProviders initialAtomValues={[[activePerformanceReportAtom, { reportName: 'test', path: 'testPath' }]]}>
            <Home />
        </TestProviders>,
    );

    const noSelectionButtons = screen.getAllByTestId(TEST_IDS.REMOTE_FOLDER_SELECTOR_BUTTON);

    expect(screen.getAllByTestId(TEST_IDS.REMOTE_SYNC_DISABLED)).toHaveLength(1);
    expect(getButtonWithText('Add new connection')).toBeDisabled();
    expect(getButtonWithText('(No connection)')).toBeDisabled();
    expect(getButtonWithText(FETCH_REMOTE_FOLDERS_LABEL)).toBeDisabled();
    noSelectionButtons.forEach((button) => {
        expect(button).toBeDisabled();
    });
});

it('Hide comparison component in Performance route', () => {
    render(
        <TestProviders initialAtomValues={[[activePerformanceReportAtom, { reportName: 'test', path: 'testPath' }]]}>
            <Performance />
        </TestProviders>,
    );

    expect(() => screen.getAllByTestId(TEST_IDS.COMPARISON_REPORT_SELECTOR)).toThrowError();
});
