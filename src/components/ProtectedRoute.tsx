// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { ReactNode } from 'react';
import { Navigate, useLocation } from 'react-router';
import ROUTES from '../definitions/Routes';
import { RouteRequirements, isHiddenInServerMode } from '../routes/routeObjectList';
import getServerConfig from '../functions/getServerConfig';
import LoadingSpinner from './LoadingSpinner';
import 'styles/components/ProtectedRoute.scss';
import useRestoreInstance from '../hooks/useRestoreInstance';

interface ProtectedRouteProps {
    children: ReactNode;
}

const ProtectedRoute = ({ children }: ProtectedRouteProps) => {
    const { instance, isLoading, hasRestoredInstance } = useRestoreInstance();
    const location = useLocation();

    // Exact-pathname lookup, so only a NAVIGATION_ITEMS route's exact path is guarded. Not guarded:
    // a route with no item (`/operations/42`), a URL under a guarded one (`/graphtree/42`, though
    // `/graphtree` is), and a trailing slash (`/tensors/`).
    const currentRoute = RouteRequirements[location.pathname];
    const needsProfiler = currentRoute?.needsProfilerReport ?? false;
    const needsPerformance = currentRoute?.needsPerformanceReport ?? false;

    // Ahead of the instance wait: whether a route exists when hosted does not depend on
    // which report is loaded, and redirecting here keeps `Layout` from mounting at the
    // hidden URL and recording a view of it before the bounce. #2101
    if (getServerConfig()?.SERVER_MODE && isHiddenInServerMode(location.pathname)) {
        return (
            <Navigate
                to={ROUTES.HOME}
                replace
            />
        );
    }

    if (!hasRestoredInstance && (isLoading || Boolean(instance))) {
        return (
            <div className='instance-loader'>
                <LoadingSpinner />
                <p>Initializing instance...</p>
            </div>
        );
    }

    if (instance && !instance?.active_report?.profiler_name && needsProfiler) {
        // eslint-disable-next-line no-console
        console.info('No memory report found, redirecting to home.', instance);

        return (
            <Navigate
                to={ROUTES.HOME}
                replace
            />
        );
    }

    if (instance && !instance?.active_report?.performance_name && needsPerformance) {
        // eslint-disable-next-line no-console
        console.info('No performance report found, redirecting to home.');

        return (
            <Navigate
                to={ROUTES.HOME}
                replace
            />
        );
    }

    return children;
};

export default ProtectedRoute;
