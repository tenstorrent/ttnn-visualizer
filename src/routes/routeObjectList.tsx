// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { matchPath } from 'react-router';
import Home from './Home';
import ROUTES, { ROUTE_PATTERNS } from '../definitions/Routes';
import { NAVIGATION_ITEMS, NavRequirement } from '../definitions/NavigationItems';
import { lazyWithReload } from '../libs/lazyWithReload';

// Every page but Home loads on first visit, so the shell doesn't carry Plotly, vis-network or
// React Flow. This module is in the shell (ProtectedRoute and ModalAwareOutlet import it), so a
// page imported statically here would be loaded on every route again. #2459
// Exported on its own so `PerformanceRoutePrefetch` warms the same chunk the route loads.
export const loadPerformanceRoute = () => import('./Performance');

const Operations = lazyWithReload(() => import('./Operations'));
const OperationDetails = lazyWithReload(() => import('./OperationDetails'));
const Tensors = lazyWithReload(() => import('./Tensors'));
const BufferSummary = lazyWithReload(() => import('./BufferSummary'));
const Styleguide = lazyWithReload(() => import('./Styleguide'));
const GraphView = lazyWithReload(() => import('./GraphView'));
const Performance = lazyWithReload(loadPerformanceRoute);
const NPE = lazyWithReload(() => import('./NPE'));
const MLIR = lazyWithReload(() => import('./MLIR'));
const MCP = lazyWithReload(() => import('./MCP'));

// Allows us to keep absolute paths in ROUTES while using relative paths in route objects
const stripFirstSlash = (path: string) => {
    return path.startsWith('/') ? path.slice(1) : path;
};

export const routeObjectList = [
    {
        index: true,
        element: <Home />,
    },
    {
        path: stripFirstSlash(ROUTES.OPERATIONS),
        element: <Operations />,
    },
    {
        path: stripFirstSlash(ROUTE_PATTERNS.OPERATION_DETAILS),
        element: <OperationDetails />,
    },
    {
        path: stripFirstSlash(ROUTES.TENSORS),
        element: <Tensors />,
    },
    {
        path: stripFirstSlash(ROUTES.BUFFERS),
        element: <BufferSummary />,
    },
    {
        path: stripFirstSlash(ROUTES.STYLEGUIDE),
        element: <Styleguide />,
    },
    {
        path: stripFirstSlash(ROUTE_PATTERNS.GRAPHTREE),
        element: <GraphView />,
    },
    {
        path: stripFirstSlash(ROUTES.PERFORMANCE),
        element: <Performance />,
    },
    {
        path: stripFirstSlash(ROUTE_PATTERNS.NPE),
        element: <NPE />,
    },
    {
        path: stripFirstSlash(ROUTE_PATTERNS.MLIR),
        element: <MLIR />,
    },
    {
        path: stripFirstSlash(ROUTES.MCP),
        element: <MCP />,
    },
    {
        path: stripFirstSlash(ROUTES.CLUSTER),
        element: null,
    },
];

interface RouteRequirements {
    needsProfilerReport?: boolean;
    needsPerformanceReport?: boolean;
}

// The instance-backed half of a navigation requirement. Only the two report requirements
// have one: cluster data and MLIR files are resolved in the client, so there is nothing
// here for the route guard to redirect on.
const INSTANCE_GUARD_BY_REQUIREMENT: Partial<Record<NavRequirement, RouteRequirements>> = {
    [NavRequirement.PROFILER_REPORT]: { needsProfilerReport: true },
    [NavRequirement.PERFORMANCE_REPORT]: { needsPerformanceReport: true },
};

// Derived from the navigation descriptors so "which report does this route need" is stated
// once. Hand-maintaining a second copy drifts silently in both directions: an item the rail
// offers that this guard bounces back to Home, or one greyed out for a reachable route.
export const RouteRequirements: Record<string, RouteRequirements> = Object.fromEntries(
    NAVIGATION_ITEMS.map((item) => [item.route, INSTANCE_GUARD_BY_REQUIREMENT[item.requirement]] as const).filter(
        (entry): entry is [string, RouteRequirements] => entry[1] !== undefined,
    ),
);

// The routes the hosted rail omits, from the same descriptors, so hiding an item and
// refusing its URL are one decision. A page-level guard per item drifted the same way the
// requirement table did: a flagged item without its own guard stayed reachable by URL. #2101
const SERVER_MODE_HIDDEN_ROUTES: readonly string[] = NAVIGATION_ITEMS.filter((item) => item.hiddenInServerMode).map(
    (item) => item.route,
);

// Prefix match rather than an exact lookup: MLIR is mounted at `/mlir/:filepath?`, so
// `/mlir/model.json` has to be refused along with `/mlir`.
export const isHiddenInServerMode = (pathname: string): boolean =>
    SERVER_MODE_HIDDEN_ROUTES.some((route) => matchPath({ path: route, end: false }, pathname) !== null);
