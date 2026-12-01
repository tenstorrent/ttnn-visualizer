// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import LoadingSpinner from './LoadingSpinner';
import { TEST_IDS } from '../definitions/TestIds';

// The same full-height centred spinner GraphView shows while its graph builds.
function RouteLoadingFallback() {
    return (
        <div
            className='graph-tree-loader'
            data-testid={TEST_IDS.ROUTE_LOADING_FALLBACK}
        >
            <LoadingSpinner />
        </div>
    );
}

export default RouteLoadingFallback;
