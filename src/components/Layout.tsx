// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Suspense, useEffect, useRef } from 'react';
import { useLocation } from 'react-router';
import { useAtomValue } from 'jotai';
import { Helmet } from 'react-helmet-async';
import { Theme, ToastContainer, ToastPosition } from 'react-toastify';
import 'styles/components/ToastOverrides.scss';

import SideNavigation from './SideNavigation';
import ServerModeBanner from './ServerModeBanner';
import { BounceIn } from './toastTransition';
import ROUTES from '../definitions/Routes';
import FooterInfobar from './FooterInfobar';
import ChromeErrorBoundary from './ChromeErrorBoundary';
import FooterFallback from './FooterFallback';
import { activePerformanceReportAtom, activeProfilerReportAtom } from '../store/app';
import { getFolderReportId } from '../functions/reportLinks';
import ReportLinkRecorder from './ReportLinkRecorder';
import ReportLoadRecorder from './ReportLoadRecorder';
import ReportChunkPrefetch from './ReportChunkPrefetch';
import FullHeightLoader from './FullHeightLoader';
import { TEST_IDS } from '../definitions/TestIds';
import ClusterRenderer from './cluster/ClusterRenderer';
import { ModalAwareOutlet } from '../libs/ModalAwareOutlet';
import FeedbackButton from './FeedbackButton';
import FileStatusOverlay from './FileStatusOverlay';
import MlirFileResultsOverlay from './mlir/MlirFileResultsOverlay';
import { initEventLogging } from '../functions/recordEvent';
import useRecordViewEngaged from '../hooks/useRecordViewEngaged';
import useRecordViewOpened from '../hooks/useRecordViewOpened';
import { isModalOpen } from '../functions/modalRoute';
import { clearReportLinkError, getReportLinkError } from '../libs/openReportFromLink';
import { createToast } from '../functions/createToastNotification';
import { ToastType } from '../definitions/ToastType';

// Reads the report atoms here rather than in `Layout`, so a report switch re-renders only the footer
function BoundedFooterInfobar() {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);
    // Switching either report retries a footer that failed to render
    const resetKey = `${getFolderReportId(activeProfilerReport) ?? ''}|${getFolderReportId(activePerformanceReport) ?? ''}`;

    return (
        <ChromeErrorBoundary
            resetKey={resetKey}
            fallback={(retry) => <FooterFallback retry={retry} />}
        >
            <FooterInfobar />
        </ChromeErrorBoundary>
    );
}

function Layout() {
    const location = useLocation();
    const isTopologyOpen = isModalOpen(location, ROUTES.CLUSTER);
    const viewContainerRef = useRef<HTMLElement>(null);

    // Starts the event-log flush lifecycle; it records nothing on its own. Here rather than at
    // module scope so importing the sender has no side effect, and so the listeners are
    // owned the way every other listener in this app is.
    useEffect(() => initEventLogging(), []);

    // Raised once the container below subscribes: StrictMode re-subscribes it, losing an earlier toast.
    useEffect(() => {
        const linkError = getReportLinkError();

        if (linkError) {
            createToast(
                `Could not open the linked report: ${linkError}`,
                { autoClose: false, onClose: clearReportLinkError },
                ToastType.ERROR,
            );
        }
    }, []);

    useRecordViewOpened();
    useRecordViewEngaged(viewContainerRef);

    return (
        <>
            <Helmet
                defaultTitle='TT-NN Visualizer'
                titleTemplate='%s | TT-NN Visualizer'
            >
                <meta charSet='utf-8' />
                <meta
                    name='description'
                    content='A comprehensive tool for visualizing and analyzing model execution, offering interactive graphs, memory plots, tensor details, buffer overviews, operation flow graphs, and multi-instance support with file or SSH-based report loading.'
                />
            </Helmet>

            <ServerModeBanner />

            {/* Wraps only the chrome that shares space with the page: the fixed footer and
                the overlays below must stay outside so the flex shell can't reposition them. */}
            <div className='app-shell'>
                <SideNavigation />

                <main ref={viewContainerRef}>
                    {/* Pages load on first visit. A navigation keeps the previous page up until the
                        next one arrives, so the fallback mostly shows on a cold load of a page URL.
                        Here rather than in ModalAwareOutlet, which Layout.spec mocks away. */}
                    <Suspense
                        fallback={
                            <FullHeightLoader
                                label='Loading page'
                                testId={TEST_IDS.ROUTE_LOADING_FALLBACK}
                            />
                        }
                    >
                        <ModalAwareOutlet />
                    </Suspense>
                    {isTopologyOpen && <ClusterRenderer />}
                </main>
            </div>

            <BoundedFooterInfobar />

            <ReportLinkRecorder />

            <ReportLoadRecorder />

            <ReportChunkPrefetch />

            <FeedbackButton />

            <FileStatusOverlay />

            <MlirFileResultsOverlay />

            <ToastContainer
                position={'bottom-right' as ToastPosition}
                autoClose={5000}
                newestOnTop={false}
                pauseOnHover={false}
                draggable={false}
                closeOnClick
                closeButton={false}
                theme={'light' as Theme}
                transition={BounceIn}
            />
        </>
    );
}

export default Layout;
