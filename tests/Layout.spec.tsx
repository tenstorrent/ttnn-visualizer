// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import { StrictMode, act } from 'react';
import type { ComponentType } from 'react';
import { HelmetProvider } from 'react-helmet-async';
import { type InitialEntry, MemoryRouter } from 'react-router';
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest';
import ROUTES from '../src/definitions/Routes';
import { TEST_IDS } from '../src/definitions/TestIds';
import { EventLogEvent, EventLogView } from '../src/definitions/EventLogEvent';
import { VIEW_ENGAGEMENT_THRESHOLD_MS } from '../src/definitions/ViewEngagement';

/**
 * Covers the shell's wiring and the one structural invariant it asserts about itself.
 *
 * `initEventLogging` is called from exactly one place, so without this spec deleting
 * that line breaks event logging entirely and fails nothing.
 *
 * The children are stubbed -- rendering the real ones drags in the router, the query
 * client and the whole atom graph -- but as identifiable markers rather than `null`, so
 * where `Layout` mounts each of them is observable. `ServerModeBanner`'s own docblock
 * claims it sits beside the navigation rather than inside it, and `Layout` comments that
 * the fixed footer and the overlays stay outside `.app-shell`; both are claims about this
 * file's markup that no unit spec of those components can see.
 */

const teardown = vi.hoisted(() => vi.fn());
const initEventLogging = vi.hoisted(() => vi.fn(() => teardown));
const recordEvent = vi.hoisted(() => vi.fn());
const persistReportLinks = vi.hoisted(() => vi.fn());
const settleReportLoads = vi.hoisted(() => vi.fn());
const axiosPost = vi.hoisted(() => vi.fn());
// Lets the footer-containment case make the footer stub throw
const footerStub = vi.hoisted(() => ({ shouldThrow: false }));
// Lets the page-loading case make the outlet suspend, as a lazy page does on a cold load
const outletStub = vi.hoisted(() => ({ shouldSuspend: false }));

vi.mock('../src/functions/recordEvent', () => ({ default: recordEvent, initEventLogging }));

vi.mock('../src/components/SideNavigation', () => ({ default: () => <div data-testid='stub-side-navigation' /> }));
vi.mock('../src/components/ServerModeBanner', () => ({ default: () => <div data-testid='stub-server-mode-banner' /> }));
vi.mock('../src/components/FooterInfobar', () => ({
    default: () => {
        if (footerStub.shouldThrow) {
            throw new Error('footer failed');
        }

        return <div data-testid='stub-footer-infobar' />;
    },
}));
vi.mock('../src/components/FeedbackButton', () => ({ default: () => null }));
vi.mock('../src/components/FileStatusOverlay', () => ({ default: () => null }));
vi.mock('../src/components/cluster/ClusterRenderer', () => ({
    default: () => <div data-testid='stub-cluster-renderer' />,
}));
vi.mock('../src/components/mlir/MlirFileResultsOverlay', () => ({ default: () => null }));
vi.mock('../src/libs/ModalAwareOutlet', () => ({
    ModalAwareOutlet: () => {
        if (outletStub.shouldSuspend) {
            // A promise that never settles keeps the page loading for the whole case
            throw new Promise(() => {});
        }

        return <div data-testid='stub-outlet' />;
    },
}));
// The real one would prefetch the Performance page and Plotly into jsdom once a report is set.
vi.mock('../src/components/ReportChunkPrefetch', () => ({
    default: () => <div data-testid='stub-report-chunk-prefetch' />,
}));
// The real hook reads the query client and the report atoms; this spec only pins that
// `Layout` mounts it (through `ReportLinkRecorder`), which is all that keeps report links recorded.
vi.mock('../src/hooks/usePersistReportLinks', () => ({ default: persistReportLinks }));
// Likewise `ReportLoadRecorder` is the only host of the settle that records a chosen report's load.
vi.mock('../src/hooks/useReportLoadSettlement', () => ({ default: settleReportLoads }));
// Only the linked-report case posts; it fails the request to leave a reason for `Layout` to show.
vi.mock('../src/libs/axiosInstance', () => ({ default: { post: axiosPost } }));

async function resetViewOpenedMemory() {
    const { resetRememberedViewPathname } = await import('../src/functions/eventLogViews');
    resetRememberedViewPathname();
}

function renderLayout(Layout: ComponentType, initialEntries: InitialEntry[] = ['/']) {
    return render(
        <StrictMode>
            <HelmetProvider>
                <MemoryRouter initialEntries={initialEntries}>
                    <Layout />
                </MemoryRouter>
            </HelmetProvider>
        </StrictMode>,
    );
}

// The first import loads the whole app shell, which can outlast a test's 5 s in a full run.
beforeAll(async () => {
    await import('../src/components/Layout');
}, 30_000);

describe('Layout event logging wiring', () => {
    beforeEach(async () => {
        await resetViewOpenedMemory();
        vi.clearAllMocks();
    });

    afterEach(() => {
        cleanup();
        vi.useRealTimers();
    });

    it('starts event logging on mount', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout);

        expect(initEventLogging).toHaveBeenCalled();
    });

    it('records the initial route once under StrictMode', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout);

        expect(recordEvent).toHaveBeenCalledTimes(1);
        expect(recordEvent).toHaveBeenCalledWith({
            event: EventLogEvent.VIEW_OPENED,
            details: { view: EventLogView.REPORTS },
        });
    });

    it('records engagement through the mounted layout hook', async () => {
        vi.useFakeTimers();
        const { default: Layout } = await import('../src/components/Layout');
        renderLayout(Layout);
        recordEvent.mockClear();

        fireEvent.pointerDown(screen.getByRole('main'));
        act(() => {
            vi.advanceTimersByTime(VIEW_ENGAGEMENT_THRESHOLD_MS);
        });

        const engagedCalls = recordEvent.mock.calls.filter(
            ([entry]) => (entry as { event: EventLogEvent }).event === EventLogEvent.VIEW_ENGAGED,
        );
        expect(engagedCalls).toEqual([
            [{ event: EventLogEvent.VIEW_ENGAGED, details: { view: EventLogView.REPORTS } }],
        ]);
    });

    it('balances every start with a teardown, including StrictMode remount', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        const { unmount } = renderLayout(Layout);

        // StrictMode deliberately mounts, unmounts and remounts in dev, so the first
        // teardown has already run by now. An unbalanced pair here would leave the
        // discarded instance's listeners attached to the shared document — the exact leak
        // the explicit teardown exists to prevent.
        expect(initEventLogging).toHaveBeenCalledTimes(2);
        expect(teardown).toHaveBeenCalledTimes(1);

        unmount();

        expect(teardown).toHaveBeenCalledTimes(2);
    });
});

describe('Layout shell placement', () => {
    beforeEach(async () => {
        await resetViewOpenedMemory();
        vi.clearAllMocks();
    });

    afterEach(() => {
        cleanup();
    });

    const renderShell = async () => {
        const { default: Layout } = await import('../src/components/Layout');

        const { container } = renderLayout(Layout);

        return container.querySelector('.app-shell');
    };

    // The rail shares horizontal space with the page, so it belongs to the flex shell.
    it('mounts the navigation inside the app shell, beside main', async () => {
        const shell = await renderShell();

        expect(shell).toContainElement(screen.getByTestId('stub-side-navigation'));
        expect(shell).toContainElement(document.querySelector('main'));
    });

    // The banner is the hosted deployment's only signpost. Inside the shell it would be a
    // flex child competing with the rail and main instead of overlaying the top of the page.
    it('mounts the server mode banner outside the app shell', async () => {
        const shell = await renderShell();

        expect(screen.getByTestId('stub-server-mode-banner')).toBeInTheDocument();
        expect(shell).not.toContainElement(screen.getByTestId('stub-server-mode-banner'));
    });

    // `Layout` says the fixed footer must stay outside so the flex shell can't reposition it.
    it('mounts the footer outside the app shell', async () => {
        const shell = await renderShell();

        expect(shell).not.toContainElement(screen.getByTestId('stub-footer-infobar'));
    });
});

describe('Layout topology overlay', () => {
    beforeEach(async () => {
        await resetViewOpenedMemory();
        vi.clearAllMocks();
    });

    afterEach(() => {
        cleanup();
    });

    it('does not render the overlay for a topology pathname with no background', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout, [ROUTES.CLUSTER]);

        expect(screen.queryByTestId('stub-cluster-renderer')).not.toBeInTheDocument();
    });

    it('renders the overlay when topology is opened over a background view', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout, [
            {
                pathname: ROUTES.CLUSTER,
                state: { background: { pathname: ROUTES.OPERATIONS, key: 'bg', search: '', hash: '', state: null } },
            },
        ]);

        expect(screen.getByTestId('stub-cluster-renderer')).toBeInTheDocument();
    });
});

describe('Layout toast transition', () => {
    beforeEach(async () => {
        await resetViewOpenedMemory();
        vi.clearAllMocks();
    });

    afterEach(() => {
        cleanup();
    });

    it('unmounts a dismissed toast once animationend fires', async () => {
        const { default: Layout } = await import('../src/components/Layout');
        const { createToast, dismissToast } = await import('../src/functions/createToastNotification');

        renderLayout(Layout);

        act(() => {
            createToast('toast-leak-probe');
        });

        const body = await screen.findByText('toast-leak-probe');
        const node = body.closest('.Toastify__toast');
        expect(node).not.toBeNull();

        act(() => {
            node!.dispatchEvent(new Event('animationend'));
        });

        act(() => {
            dismissToast();
        });

        expect(document.querySelectorAll('.Toastify__toast')).toHaveLength(1);
        expect(node).toHaveClass('toast-exit-immediate');
        expect(node).not.toHaveClass('no-toast-animation');

        // jsdom never fires animationend from CSS, so this only checks that
        // done() unmounts once the library's exit listener runs — not the
        // #2044 leak (display:none skipping the event). That guard is the
        // stylesheet spec.
        act(() => {
            node!.dispatchEvent(new Event('animationend'));
        });

        await waitFor(() => {
            expect(document.querySelectorAll('.Toastify__toast')).toHaveLength(0);
        });
    });
});

describe('Layout report-link wiring', () => {
    beforeEach(() => {
        vi.clearAllMocks();
    });

    afterEach(() => {
        cleanup();
    });

    // Recording must not depend on the footer icon being rendered, so `Layout` always mounts it.
    it('mounts the report-link recorder', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout);

        expect(persistReportLinks).toHaveBeenCalled();
    });

    it('mounts the report-load recorder', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout);

        expect(settleReportLoads).toHaveBeenCalled();
    });

    // The only host of the prefetch that loads a report's chart code before its first visit
    it('mounts the report chunk prefetch', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout);

        expect(screen.getByTestId('stub-report-chunk-prefetch')).toBeInTheDocument();
    });
});

describe('Layout page loading', () => {
    afterEach(() => {
        cleanup();
        outletStub.shouldSuspend = false;
    });

    // Pages are lazy, so the boundary that catches their load has to sit around the outlet,
    // inside main: anywhere higher would blank the navigation and footer with it.
    it('shows the loading fallback in place of a loading page, keeping the shell', async () => {
        outletStub.shouldSuspend = true;
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout);

        const main = screen.getByRole('main');
        expect(within(main).getByTestId(TEST_IDS.ROUTE_LOADING_FALLBACK)).toBeInTheDocument();
        expect(screen.getByTestId('stub-side-navigation')).toBeInTheDocument();
        expect(screen.getByTestId('stub-footer-infobar')).toBeInTheDocument();
    });

    it('shows the page once it has loaded', async () => {
        const { default: Layout } = await import('../src/components/Layout');

        renderLayout(Layout);

        expect(within(screen.getByRole('main')).getByTestId('stub-outlet')).toBeInTheDocument();
        expect(screen.queryByTestId(TEST_IDS.ROUTE_LOADING_FALLBACK)).toBeNull();
    });
});

describe('Layout linked-report error', () => {
    afterEach(() => {
        cleanup();
        window.history.replaceState(null, '', '/');
    });

    // StrictMode re-subscribes the toast container, which loses a toast raised before `Layout` mounts.
    it('shows why a link could not be opened, once under StrictMode, until it is closed', async () => {
        const { getReportLinkError, openReportFromLink } = await import('../src/libs/openReportFromLink');
        window.history.replaceState(null, '', '/?profiler_path=/no/such/report');
        axiosPost.mockRejectedValueOnce(new Error('No memory report (db.sqlite) at /no/such/report.'));
        expect(await openReportFromLink(vi.fn())).toBe(false);

        const { default: Layout } = await import('../src/components/Layout');
        renderLayout(Layout);

        const body = await screen.findByText(
            'Could not open the linked report: No memory report (db.sqlite) at /no/such/report.',
        );
        expect(document.querySelectorAll('.Toastify__toast')).toHaveLength(1);

        const toast = body.closest('.Toastify__toast')!;
        fireEvent.click(toast);
        act(() => {
            toast.dispatchEvent(new Event('animationend'));
        });

        await waitFor(() => expect(getReportLinkError()).toBeNull());
    });
});

// The footer is always mounted, so a fault in it used to reach the router's root error page and
// replace every route. `Layout` wraps it in a boundary that a report switch retries.
describe('Layout footer containment', () => {
    // React's development build re-dispatches a render error as a window `error` event, which jsdom
    // reports as uncaught even though the boundary caught it
    const suppressReportedError = (event: ErrorEvent) => event.preventDefault();

    beforeEach(async () => {
        await resetViewOpenedMemory();
        vi.clearAllMocks();
        footerStub.shouldThrow = true;
        vi.spyOn(console, 'error').mockImplementation(() => {});
        window.addEventListener('error', suppressReportedError);
    });

    afterEach(async () => {
        cleanup();
        footerStub.shouldThrow = false;
        window.removeEventListener('error', suppressReportedError);
        vi.restoreAllMocks();

        const { getDefaultStore } = await import('jotai');
        const { activePerformanceReportAtom, operationRangeAtom, selectedOperationRangeAtom } =
            await import('../src/store/app');
        const store = getDefaultStore();

        store.set(activePerformanceReportAtom, null);
        store.set(operationRangeAtom, null);
        store.set(selectedOperationRangeAtom, null);
    });

    it('keeps the shell when the footer throws, and retries the footer on a report switch', async () => {
        const { default: Layout } = await import('../src/components/Layout');
        const { getDefaultStore } = await import('jotai');
        const { activePerformanceReportAtom } = await import('../src/store/app');

        renderLayout(Layout);

        expect(screen.getByTestId('stub-side-navigation')).toBeInTheDocument();
        expect(screen.queryByTestId('stub-footer-infobar')).not.toBeInTheDocument();

        footerStub.shouldThrow = false;
        act(() => {
            getDefaultStore().set(activePerformanceReportAtom, { path: '/reports/b', reportName: 'b' });
        });

        expect(await screen.findByTestId('stub-footer-infobar')).toBeInTheDocument();
    });

    it('shows the failed footer, and resets the hidden range when retried from it', async () => {
        const { default: Layout } = await import('../src/components/Layout');
        const { getDefaultStore } = await import('jotai');
        const { operationRangeAtom, selectedOperationRangeAtom } = await import('../src/store/app');
        const store = getDefaultStore();

        store.set(operationRangeAtom, [1, 50]);
        store.set(selectedOperationRangeAtom, [10, 20]);

        renderLayout(Layout);

        expect(screen.getByRole('alert')).toHaveTextContent('The footer failed to load');

        footerStub.shouldThrow = false;
        fireEvent.click(screen.getByRole('button', { name: 'Reset range and retry' }));

        expect(await screen.findByTestId('stub-footer-infobar')).toBeInTheDocument();
        expect(store.get(selectedOperationRangeAtom)).toEqual([1, 50]);
    });
});
