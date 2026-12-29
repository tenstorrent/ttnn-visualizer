// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useEffect, useMemo, useRef, useState } from 'react';
import { Callout, Intent, Spinner } from '@blueprintjs/core';
import { useNpeSummary, useNpeWindow } from '../../hooks/useAPI';
import assembleWindowedNpeData, { buildTimestepSkeleton } from '../../functions/assembleWindowedNpeData';
import getResponseError from '../../functions/getResponseError';
import { NPEValidationError, NpeTraceOrigin } from '../../definitions/NPEData';
import { TEST_IDS } from '../../definitions/TestIds';
import { NpeSummary } from '../../model/NPEModel';
import NPEProcessingStatus from '../NPEProcessingStatus';
import NPEView from './NPEViewComponent';
import { validateNpeVersion } from '../../functions/validateNpeData';
import type { NpeLoadAttemptController } from '../../hooks/useNpeLoadAttempt';

interface NpeWindowedViewProps {
    fileName: string | null;
    origin: NpeTraceOrigin;
    loadAttempt: NpeLoadAttemptController;
}

// #861 PoC container: drives the selected timestep, fetches only that step's
// window, and feeds an assembled NPEData into the unchanged NPEView. Scrubbing
// updates `selectedTimestep`, which refetches the next window.
const NpeWindowedView = ({ fileName, origin, loadAttempt }: NpeWindowedViewProps) => {
    const [selectedTimestep, setSelectedTimestep] = useState(0);
    const initialisedSummary = useRef<NpeSummary | null>(null);
    const {
        data: summary,
        isLoading: isLoadingSummary,
        isError: isSummaryError,
        error: summaryError,
    } = useNpeSummary(fileName, origin);
    const {
        data: npeWindow,
        isError: isWindowError,
        error: windowError,
    } = useNpeWindow(fileName, origin, selectedTimestep);

    // Reset + open on the first populated timestep whenever a NEW summary arrives
    // (t=0 is commonly idle). Keying off summary identity — not a one-shot flag —
    // re-runs on a same-name re-upload (the mount `key` is unchanged, but the
    // refetched summary is a fresh object), which re-clamps `selectedTimestep`. A
    // stale index left over from a longer previous report would otherwise point
    // past the new trace and 404 every window with no way back.
    useEffect(() => {
        if (summary && initialisedSummary.current !== summary) {
            initialisedSummary.current = summary;
            const firstActive = summary.timesteps.active_count.findIndex((count) => count > 0);
            setSelectedTimestep(firstActive > 0 ? firstActive : 0);
        }
    }, [summary]);

    // Stable per-step aggregate skeleton for the timeline, built once per summary
    // so scrubbing neither rebuilds ~54k step objects nor churns the timeline's
    // O(n_timesteps) heat-bar memo.
    const versionError = useMemo(
        () => (summary ? validateNpeVersion(summary.common_info?.version) : NPEValidationError.OK),
        [summary],
    );
    const baseTimestepData = useMemo(
        () => (summary && versionError === NPEValidationError.OK ? buildTimestepSkeleton(summary) : null),
        [summary, versionError],
    );

    // Assemble at `selectedTimestep` (not `npeWindow.t`) so an in-flight seek keeps
    // the previous frame on the rendered step instead of flashing empty.
    // The fabric-event flag travels with the frame so the view never gets a frame
    // without it and falls back to deciding from the window's transfers (#2356).
    const frame = useMemo(
        () =>
            summary && npeWindow && baseTimestepData
                ? {
                      npeData: assembleWindowedNpeData(summary, npeWindow, baseTimestepData, selectedTimestep),
                      hasFabricEvents: summary.has_fabric_events,
                  }
                : null,
        [summary, npeWindow, baseTimestepData, selectedTimestep],
    );
    const npeData = frame?.npeData ?? null;
    useEffect(() => {
        if (loadAttempt.id === null) {
            return;
        }

        if (isSummaryError) {
            loadAttempt.fail(loadAttempt.id, NPEValidationError.DEFAULT, summaryError);
        } else if (summary && summary.n_timesteps === 0) {
            loadAttempt.fail(loadAttempt.id, NPEValidationError.EMPTY_NPE_TRACE);
        } else if (versionError !== NPEValidationError.OK) {
            loadAttempt.fail(loadAttempt.id, versionError);
        } else if (isWindowError && !isLoadingSummary && !npeData) {
            loadAttempt.fail(loadAttempt.id, NPEValidationError.DEFAULT, windowError);
        } else if (npeData) {
            loadAttempt.complete(loadAttempt.id);
        }
    }, [
        isLoadingSummary,
        isSummaryError,
        isWindowError,
        loadAttempt,
        npeData,
        summary,
        summaryError,
        versionError,
        windowError,
    ]);

    if (!fileName) {
        return null;
    }

    let content;
    // A failed summary (index build) is fatal — there is no trace to render.
    if (isSummaryError) {
        content = (
            <Callout
                intent={Intent.DANGER}
                title='Unable to load NPE report'
            >
                {getResponseError(summaryError)}
            </Callout>
        );
    } else if (summary && summary.n_timesteps === 0) {
        // Same EMPTY_NPE_TRACE UX as the whole-file path — avoid a forked Callout.
        // Nothing to scrub; t=0 is out of range so do not wait on a window forever.
        content = (
            <NPEProcessingStatus
                errorCode={NPEValidationError.EMPTY_NPE_TRACE}
                dataVersion={summary.common_info?.version ?? null}
                hasUploadedFile
                isLoading={false}
            />
        );
    } else if (summary && versionError !== NPEValidationError.OK) {
        content = (
            <NPEProcessingStatus
                errorCode={versionError}
                dataVersion={summary.common_info?.version ?? null}
                hasUploadedFile
                isLoading={false}
            />
        );
    } else if (!frame) {
        // No frame yet: surface a first-window failure instead of trapping the user on
        // an infinite spinner; otherwise the index/first window is still loading. While
        // the summary is still loading, always show "Processing…" — a window request
        // that races ahead of the index (e.g. the guaranteed t=0 404 on an empty trace)
        // must not flash an error before the summary resolves the real state.
        if (isWindowError && !isLoadingSummary) {
            content = (
                <Callout
                    intent={Intent.DANGER}
                    title='Unable to load NPE timestep'
                >
                    {getResponseError(windowError)}
                </Callout>
            );
        } else {
            content = (
                <div className='npe-windowed-loading'>
                    <Spinner size={20} />
                    <span>{isLoadingSummary ? 'Processing…' : 'Loading timestep…'}</span>
                </div>
            );
        }
    } else {
        // A frame is available. If the current seek's window failed, degrade in place:
        // keep the summary + scrubber (so the user can seek elsewhere and recover) and
        // show a non-blocking notice rather than replacing the whole view with an
        // unrecoverable error box.
        content = (
            <>
                {isWindowError && (
                    <Callout
                        intent={Intent.WARNING}
                        title='Timestep failed to load'
                    >
                        Showing the last loaded timestep. {getResponseError(windowError)}
                    </Callout>
                )}
                <NPEView
                    npeData={frame.npeData}
                    timelineData={baseTimestepData ?? undefined}
                    hasFabricEvents={frame.hasFabricEvents}
                    selectedTimestep={selectedTimestep}
                    onSelectedTimestepChange={setSelectedTimestep}
                    reportKey={fileName}
                />
            </>
        );
    }

    return <div data-testid={TEST_IDS.NPE_WINDOWED_VIEW}>{content}</div>;
};

export default NpeWindowedView;
