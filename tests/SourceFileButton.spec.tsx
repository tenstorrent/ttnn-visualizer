// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { ComponentProps } from 'react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import SourceFileButton from '../src/components/operation-details/SourceFileButton';
import { ReportLocation } from '../src/definitions/Reports';
import { StackSourceOrigin, StackTraceLanguage } from '../src/definitions/StackTrace';
import { profilerReportLocationAtom } from '../src/store/app';
import { MOCK_FULL_GIT_SHA, MOCK_HTTP_GIT_URL, MOCK_SHORT_GIT_SHA } from './helpers/gitFixtures';
import { TestProviders } from './helpers/TestProviders';
import { DrilldownTarget, EventLogEvent } from '../src/definitions/EventLogEvent';

const { recordEvent } = vi.hoisted(() => ({ recordEvent: vi.fn() }));

vi.mock('../src/functions/recordEvent', () => ({ default: recordEvent }));

const isSourceFileAvailable = vi.fn();
const readRemoteFile = vi.fn();
const mockUseReportMetadata = vi.fn();

const { remoteMockState } = vi.hoisted(() => ({
    remoteMockState: {
        selectedConnection: null as { username?: string; host?: string } | null,
    },
}));

vi.mock('../src/hooks/useRemote', () => ({
    default: () => ({
        readRemoteFile,
        isSourceFileAvailable,
        persistentState: remoteMockState,
    }),
}));

vi.mock('../src/hooks/useAPI.tsx', async (importOriginal) => {
    const actual = await importOriginal<typeof import('../src/hooks/useAPI.tsx')>();
    return {
        ...actual,
        useReportMetadata: () => mockUseReportMetadata(),
    };
});

type SourceFileButtonProps = Partial<ComponentProps<typeof SourceFileButton>>;

const DEFAULT_PROPS = {
    filePath: '/models/x.py',
    sourceFileId: null,
    lineNumber: 2,
    language: StackTraceLanguage.PYTHON,
} satisfies SourceFileButtonProps;

const renderButton = (
    props: SourceFileButtonProps = {},
    initialAtomValues: Parameters<typeof TestProviders>[0]['initialAtomValues'] = [],
) =>
    render(
        <SourceFileButton
            {...DEFAULT_PROPS}
            {...props}
        />,
        {
            wrapper: ({ children }) => <TestProviders initialAtomValues={initialAtomValues}>{children}</TestProviders>,
        },
    );

const openSourceOverlay = async (pathText: string | RegExp = '/models/x.py') => {
    fireEvent.click(screen.getByRole('button', { name: 'Source' }));
    expect(await screen.findByText(pathText)).toBeInTheDocument();
};

const getOverlayGitLink = () => {
    const path = document.querySelector('.stack-trace-path');
    expect(path).not.toBeNull();
    return within(path as HTMLElement).getByRole('link');
};

beforeEach(() => {
    vi.clearAllMocks();
    remoteMockState.selectedConnection = null;
    mockUseReportMetadata.mockReturnValue({ data: undefined });
    isSourceFileAvailable.mockResolvedValue({ available: true, source: StackSourceOrigin.Path });
    readRemoteFile.mockResolvedValue({ data: 'line1\nline2', error: null, resolvedPath: '/models/x.py' });
});

afterEach(cleanup);

describe('SourceFileButton', () => {
    it('always renders the button labelled "Source"', () => {
        renderButton();

        expect(screen.getByRole('button', { name: 'Source' })).toBeInTheDocument();
    });

    it('opens the source overlay with file contents when the source is available', async () => {
        renderButton();

        await openSourceOverlay();

        expect(readRemoteFile).toHaveBeenCalledWith('/models/x.py', null);
        expect(screen.queryByText('Commit:')).not.toBeInTheDocument();
    });

    it('shows a commit link in the overlay when HTTP git metadata is present', async () => {
        mockUseReportMetadata.mockReturnValue({
            data: { gitUrl: MOCK_HTTP_GIT_URL, gitSha: MOCK_FULL_GIT_SHA },
        });
        renderButton();

        await openSourceOverlay();

        const link = getOverlayGitLink();
        expect(link).toHaveAttribute('href', `https://github.com/foo/bar/commit/${MOCK_FULL_GIT_SHA}`);
        expect(link).toHaveTextContent(MOCK_SHORT_GIT_SHA);
    });

    it('prefixes the remote connection in the overlay path', async () => {
        remoteMockState.selectedConnection = { username: 'alice', host: 'server.example' };
        mockUseReportMetadata.mockReturnValue({
            data: { gitUrl: MOCK_HTTP_GIT_URL, gitSha: MOCK_FULL_GIT_SHA },
        });

        renderButton({}, [[profilerReportLocationAtom, ReportLocation.REMOTE]]);

        await openSourceOverlay('[alice@server.example] /models/x.py');

        expect(screen.getByText('[alice@server.example] /models/x.py')).toBeInTheDocument();
        expect(screen.getByText('Commit:')).toBeInTheDocument();
    });

    it('shows commit info beside the path in the overlay error path', async () => {
        mockUseReportMetadata.mockReturnValue({
            data: { gitUrl: MOCK_HTTP_GIT_URL, gitSha: MOCK_FULL_GIT_SHA },
        });
        readRemoteFile.mockResolvedValue({
            data: null,
            error: 'Could not read source file',
            resolvedPath: '/models/x.py',
        });
        renderButton();

        await openSourceOverlay();

        expect(screen.getByText('Could not read source file')).toBeInTheDocument();
        const link = getOverlayGitLink();
        expect(link).toHaveAttribute('href', `https://github.com/foo/bar/commit/${MOCK_FULL_GIT_SHA}`);
    });

    it('does not subscribe to report metadata until the overlay is opened', async () => {
        renderButton();

        expect(mockUseReportMetadata).not.toHaveBeenCalled();

        await openSourceOverlay();

        expect(mockUseReportMetadata).toHaveBeenCalled();
    });

    it('does not open the overlay and disables the button when the source is unavailable', async () => {
        isSourceFileAvailable.mockResolvedValue({ available: false, source: null });
        renderButton();

        const button = screen.getByRole('button', { name: 'Source' });
        fireEvent.click(button);

        await waitFor(() => expect(button).toBeDisabled());
        expect(readRemoteFile).not.toHaveBeenCalled();
        expect(screen.queryByText('/models/x.py')).not.toBeInTheDocument();
        expect(mockUseReportMetadata).not.toHaveBeenCalled();
    });

    it.each([
        ['hover', (button: HTMLElement) => fireEvent.mouseEnter(button)],
        ['focus', (button: HTMLElement) => act(() => button.focus())],
    ])('disables the button with the unavailable tooltip when its %s probe fails', async (_, probeBy) => {
        isSourceFileAvailable.mockRejectedValue(new Error('Network Error'));
        renderButton();

        const button = screen.getByRole('button', { name: 'Source' });
        probeBy(button);

        await waitFor(() => expect(button).toBeDisabled());
        expect(await screen.findByText('Source file is not available')).toBeInTheDocument();
    });

    // A failed hover probe disables the button, so it asks again only once remounted, as on dev.
    // `rerender` keeps the provider's QueryClient, so the remount sees the cached error.
    it('asks again once it remounts after its hover probe failed', async () => {
        isSourceFileAvailable.mockRejectedValueOnce(new Error('Network Error'));
        const sourceButton = (key: string) => (
            <SourceFileButton
                key={key}
                {...DEFAULT_PROPS}
            />
        );
        const { rerender } = render(sourceButton('first'), { wrapper: TestProviders });
        fireEvent.mouseEnter(screen.getByRole('button', { name: 'Source' }));
        await waitFor(() => expect(screen.getByRole('button', { name: 'Source' })).toBeDisabled());

        rerender(sourceButton('remounted'));
        const button = screen.getByRole('button', { name: 'Source' });
        expect(button).toBeEnabled();
        fireEvent.click(button);

        expect(await screen.findByText('/models/x.py')).toBeInTheDocument();
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(2);
    });

    it("opens a hover button's file on the answer an eager button already has", async () => {
        render(
            <>
                <SourceFileButton
                    {...DEFAULT_PROPS}
                    testId='eager-source'
                    eagerProbe
                />
                <SourceFileButton
                    {...DEFAULT_PROPS}
                    testId='hover-source'
                />
            </>,
            { wrapper: TestProviders },
        );
        await waitFor(() => expect(screen.getByTestId('eager-source')).toBeEnabled());

        const hoverButton = screen.getByTestId('hover-source');
        expect(hoverButton).toBeEnabled();
        fireEvent.click(hoverButton);

        expect(await screen.findByText('/models/x.py')).toBeInTheDocument();
        expect(isSourceFileAvailable).toHaveBeenCalledTimes(1);
    });

    it('reads nothing when it unmounts before its click probe answers', async () => {
        let answer!: (value: { available: boolean; source: StackSourceOrigin }) => void;
        isSourceFileAvailable.mockReturnValue(
            new Promise((resolve) => {
                answer = resolve;
            }),
        );
        const { unmount } = renderButton();
        fireEvent.click(screen.getByRole('button', { name: 'Source' }));
        await waitFor(() => expect(isSourceFileAvailable).toHaveBeenCalledTimes(1));

        unmount();
        await act(async () => {
            answer({ available: true, source: StackSourceOrigin.Path });
            await new Promise((resolve) => {
                setTimeout(resolve, 0);
            });
        });

        expect(readRemoteFile).not.toHaveBeenCalled();
    });

    it('reads nothing when its file changes and changes back before its click probe answers', async () => {
        let answer!: (value: { available: boolean; source: StackSourceOrigin }) => void;
        isSourceFileAvailable.mockReturnValueOnce(
            new Promise((resolve) => {
                answer = resolve;
            }),
        );
        const { rerender } = renderButton();
        fireEvent.click(screen.getByRole('button', { name: 'Source' }));
        await waitFor(() => expect(isSourceFileAvailable).toHaveBeenCalledTimes(1));

        rerender(
            <SourceFileButton
                {...DEFAULT_PROPS}
                filePath='/models/y.py'
            />,
        );
        rerender(<SourceFileButton {...DEFAULT_PROPS} />);
        await act(async () => {
            answer({ available: true, source: StackSourceOrigin.Path });
            await new Promise((resolve) => {
                setTimeout(resolve, 0);
            });
        });

        expect(readRemoteFile).not.toHaveBeenCalled();
    });

    it('is disabled when there is neither a file path nor a source file id', () => {
        renderButton({ filePath: '', sourceFileId: null });

        expect(screen.getByRole('button', { name: 'Source' })).toBeDisabled();
    });

    it('shows an explanatory tooltip when the button is disabled', async () => {
        renderButton({ filePath: '', sourceFileId: null });

        fireEvent.mouseEnter(screen.getByRole('button', { name: 'Source' }));

        expect(await screen.findByText('No file path found for this stack trace')).toBeInTheDocument();
    });
});

describe('SourceFileButton drill-down event', () => {
    it('records opening the source file once it is shown', async () => {
        renderButton();

        await openSourceOverlay();

        expect(recordEvent).toHaveBeenCalledExactlyOnceWith({
            event: EventLogEvent.DRILLDOWN_OPENED,
            details: { drilldown_target: DrilldownTarget.SOURCE_FILE },
        });
    });

    it('records nothing when the source is unavailable', async () => {
        isSourceFileAvailable.mockResolvedValue({ available: false, source: null });
        renderButton();

        fireEvent.click(screen.getByRole('button', { name: 'Source' }));

        await waitFor(() => expect(isSourceFileAvailable).toHaveBeenCalled());
        expect(recordEvent).not.toHaveBeenCalled();
    });

    it('records a read that failed, since the overlay still opened to show why', async () => {
        // `readRemoteFile` never rejects: a failed read comes back as an `error` the overlay shows.
        readRemoteFile.mockResolvedValue({ data: null, resolvedPath: null, error: 'Permission denied' });
        renderButton();

        fireEvent.click(screen.getByRole('button', { name: 'Source' }));

        await waitFor(() => expect(recordEvent).toHaveBeenCalled());
        expect(recordEvent).toHaveBeenCalledExactlyOnceWith({
            event: EventLogEvent.DRILLDOWN_OPENED,
            details: { drilldown_target: DrilldownTarget.SOURCE_FILE },
        });
    });
});
