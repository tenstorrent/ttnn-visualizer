// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import React from 'react';
import ReactDOM from 'react-dom/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { FocusStyleManager, OverlaysProvider } from '@blueprintjs/core';
// React Flow's base sheet goes first, as it did before the pages were split out: the graph's
// stylesheets override it at equal specificity, so they have to come after it in the CSS bundle.
import '@xyflow/react/dist/style.css';
import './index.scss';
import { HelmetProvider } from 'react-helmet-async';
import { RouterProvider, createBrowserRouter } from 'react-router';
import ErrorPage from './ErrorPage';
import Layout from './components/Layout';
import getServerConfig from './functions/getServerConfig';
import { SocketProvider } from './libs/SocketProvider';
import { routeObjectList } from './routes/routeObjectList';
import ProtectedRoute from './components/ProtectedRoute';
import { startWithReportLink } from './libs/openReportFromLink';
import { applyReportQueryLifetimes } from './functions/reportQueryLifetimes';

// A function, so the router reads the URL after `openReportFromLink` strips a link's paths from it.
const createRouter = () =>
    createBrowserRouter(
        [
            {
                path: '*',
                element: (
                    <ProtectedRoute>
                        <Layout />
                    </ProtectedRoute>
                ),
                errorElement: <ErrorPage />,
                children: routeObjectList,
            },
        ],
        {
            basename: getServerConfig().BASE_PATH,
        },
    );

FocusStyleManager.onlyShowFocusOnTabs();

const queryClient = new QueryClient({
    defaultOptions: {
        queries: {
            // Messes with Plotly event handling and we don't really need this anyway
            refetchOnWindowFocus: false,
        },
    },
});
applyReportQueryLifetimes(queryClient);

const renderApp = () => {
    const router = createRouter();

    ReactDOM.createRoot(document.getElementById('root')!).render(
        <QueryClientProvider client={queryClient}>
            <HelmetProvider>
                <React.StrictMode>
                    <SocketProvider>
                        <OverlaysProvider>
                            <RouterProvider router={router} />
                        </OverlaysProvider>
                    </SocketProvider>
                </React.StrictMode>
            </HelmetProvider>
        </QueryClientProvider>,
    );
};

void startWithReportLink(renderApp);
