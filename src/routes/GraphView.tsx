// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { Callout, Intent } from '@blueprintjs/core';
import { type ReactNode, useMemo } from 'react';
import { Helmet } from 'react-helmet-async';
import { useParams } from 'react-router';

import { useAtomValue } from 'jotai';
import {
    useGetDeviceOperationListPerf,
    useLinkedPerformanceReport,
    useOperationRecords,
    useOperationSummaries,
} from '../hooks/useAPI';
import OperationGraph from '../components/operation-graph/OperationGraphReactFlow';
import FullHeightLoader from '../components/FullHeightLoader';
import { filterByOperationRange } from '../functions/filterByOperationRange';
import getResponseError from '../functions/getResponseError';
import indexFirstById from '../functions/indexFirstById';
import useClearSelectedBuffer from '../hooks/useClearSelectedBuffer';
import { activePerformanceReportFolderNameAtom, selectedOperationRangeAtom } from '../store/app';
import { PerfOverlaySource } from '../functions/perfOverlay';

const GRAPH_LOAD_ERROR_TITLE = 'Unable to load the graph';

const GraphView = () => {
    // Records and summaries, not the full list: each operation's captured graph is fetched
    // only when its device operations are expanded, and the summaries carry the counts
    // and names the graph shows before then. #2460
    const { data: operationList, error: recordsError } = useOperationRecords();
    const { data: operationSummaries, error: summariesError } = useOperationSummaries();
    // Either one failing leaves its data undefined for good, which read as loading would be a
    // spinner that never resolves. #1999
    const loadError =
        (operationList === undefined ? recordsError : null) ??
        (operationSummaries === undefined ? summariesError : null);
    const { operationId } = useParams<{ operationId?: string }>();
    const selectedOperationRange = useAtomValue(selectedOperationRangeAtom);
    // Read alongside the report rather than out of it: `useLinkedPerformanceReport`
    // resolves the name internally and returns only the data, which cannot
    // distinguish "nothing selected" from "selected and still in flight". #1880
    const activeReportFolderName = useAtomValue(activePerformanceReportFolderNameAtom);
    // The link-pinned report, so a perf-tab view filter can neither hide the
    // report from the overlay nor break the match below (#1812).
    const { data: perfReport } = useLinkedPerformanceReport();
    // Canonical "do the loaded reports belong to the same run?" signal. This is
    // the same name-based lock-step match used by `useReportLinkMatch`: returns
    // `[]` whenever the loaded perf report doesn't line up with the profiler
    // report, which the overlay must treat as UNLINKED rather than READY.
    const matchedPerfOps = useGetDeviceOperationListPerf();

    useClearSelectedBuffer();

    // The whole segment, not a numeric prefix: `parseInt` turned `/graphtree/5abc`
    // into op 5 and `/graphtree/1.5` into op 1, selecting a real node for a malformed
    // path, and a bare non-numeric segment reached the graph as `NaN`. #2007
    const namedOperationId = useMemo(() => {
        if (operationId === undefined || !/^\d+$/.test(operationId)) {
            return undefined;
        }
        const parsed = Number(operationId);
        return Number.isSafeInteger(parsed) ? parsed : undefined;
    }, [operationId]);

    const filteredOperationList = useMemo(
        () =>
            selectedOperationRange && operationList
                ? filterByOperationRange(operationList, selectedOperationRange)
                : operationList,
        [operationList, selectedOperationRange],
    );

    // Stable for the summaries' lifetime, so the memoised info panel is not re-rendered by it.
    // First per id, as `useOperationLabels` indexes the same summaries, so the panel and the
    // labels agree should an id ever repeat.
    const summaryById = useMemo(
        () => indexFirstById(operationSummaries, (summary) => summary.id),
        [operationSummaries],
    );

    // Source overlay rows from the matched op list so the row `id` is the
    // *profiler* op id (what the graph keys on), not the perf-table row index.
    // The two id spaces often coincide for simple non-tracing runs, which is
    // why the previous "rows from perfReport.report directly" approach passed
    // most of the time and then silently mis-matched on mixed-run reports.
    const perfOverlayRows = useMemo<PerfOverlaySource[] | undefined>(() => {
        if (matchedPerfOps.length === 0) {
            return undefined;
        }
        return matchedPerfOps.flatMap((op) => {
            const deviceTime = op.perfData?.device_time;
            if (deviceTime === undefined) {
                return [];
            }
            const parsedDeviceTime = parseFloat(deviceTime);
            return [
                {
                    id: op.id,
                    device_time: Number.isFinite(parsedDeviceTime) ? parsedDeviceTime : null,
                },
            ];
        });
    }, [matchedPerfOps]);

    // The overlay needs to distinguish "no perf report loaded at all"
    // (UNAVAILABLE) from "loaded but doesn't match this graph" (UNLINKED).
    // `perfOverlayRows` collapses both into "empty"; this flag preserves the
    // distinction, which is what the toggle's disabled tooltip reads. Keyed on
    // the selection rather than the row count, so a report that parsed to zero
    // rows still reads as loaded instead of telling the user to load the report
    // they already have. The query resolves an empty report when nothing is
    // selected, so its data alone cannot answer this. #1880
    const isPerfReportLoaded = activeReportFolderName !== null && perfReport !== undefined;

    let content: ReactNode;
    if (loadError) {
        content = (
            <Callout
                intent={Intent.DANGER}
                title={GRAPH_LOAD_ERROR_TITLE}
            >
                {getResponseError(loadError)}
            </Callout>
        );
    } else if (filteredOperationList === undefined || operationSummaries === undefined) {
        // An empty list is a range that selected nothing, not a pending fetch: reading
        // it as loading left a spinner that never resolved. #1999
        content = <FullHeightLoader label='Loading graph' />;
    } else {
        content = (
            <OperationGraph
                operationList={filteredOperationList}
                summaryById={summaryById}
                operationId={namedOperationId}
                perfRows={perfOverlayRows}
                isPerfReportLoaded={isPerfReportLoaded}
            />
        );
    }

    return (
        <div className='data-padding'>
            <Helmet title='GraphTree' />

            {content}
        </div>
    );
};

export default GraphView;
