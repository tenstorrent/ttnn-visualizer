// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Sizes inside the scaled viewport are graph units, not screen pixels. The SCSS
// divides by the live zoom to hold an on-screen floor for a node's perf bar and rank
// badge and the critical path's edges, without which they wash out at exactly the
// zoom a whole report fits in. #1610 #1902
export const GRAPH_ZOOM_VAR = '--op-graph-zoom';

// On an edge's path below the zoom its label drops at. #1902
export const EDGE_OVERVIEW_CLASS = 'op-graph-edge-overview';

// d3-zoom emits a new scale nearly every frame, and the property above is
// inherited by every node and edge, so an unquantised write invalidates style for
// the whole graph per frame. Buckets are proportional rather than a fixed step
// because the zoom range spans 0.02–3: absolute tenths collapse the entire
// overview range to 0, which would divide by zero in the SCSS and drop the
// declaration. A 1.1 ratio holds the bar floor within ~5% of true. #1610
const GRAPH_ZOOM_BUCKET_RATIO = 1.1;

/**
 * Zoom rounded to the nearest proportional bucket. Falls back to `1` — the
 * SCSS's own fallback — for non-positive or non-finite input, so a degenerate
 * transform can never write a value that invalidates the geometry dividing by it.
 */
export const getQuantisedGraphZoom = (zoom: number): number => {
    if (!Number.isFinite(zoom) || zoom <= 0) {
        return 1;
    }
    const bucket = Math.round(Math.log(zoom) / Math.log(GRAPH_ZOOM_BUCKET_RATIO));
    return GRAPH_ZOOM_BUCKET_RATIO ** bucket;
};
