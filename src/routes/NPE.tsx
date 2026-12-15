// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { useCallback, useEffect, useMemo, useState } from 'react';
import { Helmet } from 'react-helmet-async';
import { useAtomValue } from 'jotai';
import { useParams } from 'react-router';
import NPEFileLoader from '../components/npe/NPEFileLoader';
import NPEView from '../components/npe/NPEViewComponent';
import NpeWindowedView from '../components/npe/NpeWindowedView';
import { useNPETimelineFile, useNpe } from '../hooks/useAPI';
import { activeNpeOpTraceAtom, activePerformanceReportAtom } from '../store/app';
import { NPEData } from '../model/NPEModel';
import getServerConfig from '../functions/getServerConfig';
import NPEProcessingStatus from '../components/NPEProcessingStatus';
import NPEDemoSelect, { NPEDemoData } from '../components/npe/NPEDemoSelect';
import { NPEValidationError, NpeTraceOrigin } from '../definitions/NPEData';
import { getNpeValidationErrorFromFetch } from '../functions/getNpeValidationErrorFromFetch';
import { validateNpeData } from '../functions/validateNpeData';
import { ReportSource } from '../definitions/EventLogEvent';
import useNpeLoadAttempt from '../hooks/useNpeLoadAttempt';

const NPE = () => {
    const { filepath } = useParams<{ filepath?: string }>();
    const npeFileName = useAtomValue(activeNpeOpTraceAtom);
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);
    const isServerMode = !!getServerConfig()?.SERVER_MODE;
    // #861: the windowed view replaces the whole-file path, skipping its full fetch
    // (exactly what fails on large files: past V8's string limit it cannot parse) and
    // rendering NPEView from per-timestep windowed fetches instead. It reads an
    // uploaded report, or a performance report's trace named in the URL, which the
    // performance table links to (#2461); the URL wins, being what the user followed.
    // Enabled in both local dev and local prod, disabled under SERVER_MODE — the
    // same boundary as the @local_only gate on /api/npe/{summary,window}, whose
    // index build isn't hosted-safe yet (#1802). Hosted keeps the whole-file
    // path; exit criterion is deciding hosted-safety, then dropping the fork.
    const isWindowedView = !isServerMode && (!!filepath || !!npeFileName);
    const windowedOrigin = filepath ? NpeTraceOrigin.PERFORMANCE_REPORT : NpeTraceOrigin.UPLOAD;
    const windowedFileName = filepath ?? npeFileName;
    // Only one of these queries is enabled at a time; scope "loading" to the
    // active one so a disabled sibling cannot keep the spinner up after restore.
    // The windowed view skips both (#861).
    const isNpeQueryEnabled = !filepath && !isWindowedView && npeFileName !== null;
    const isTimelineQueryEnabled = Boolean(filepath) && !isWindowedView;
    const {
        data: loadedData,
        isLoading: isLoadingNpe,
        error: httpError,
    } = useNpe(isNpeQueryEnabled ? npeFileName : null);
    const {
        data: loadedTimeline,
        isLoading: isLoadingTimeline,
        error: timelineHttpError,
    } = useNPETimelineFile(isTimelineQueryEnabled ? filepath : undefined);
    const [demoData, setDemoData] = useState<NPEData | null>(null);
    const [selectedDemo, setSelectedDemo] = useState<NPEDemoData | null>(null);
    const { begin: beginLoadAttempt, controller: loadAttempt } = useNpeLoadAttempt();
    const handleUploadAccepted = useCallback(() => {
        setSelectedDemo(null);
        setDemoData(null);
        beginLoadAttempt(ReportSource.UPLOAD);
    }, [beginLoadAttempt]);
    const handleDemoSelected = useCallback(() => beginLoadAttempt(ReportSource.DEMO), [beginLoadAttempt]);

    const npeData = useMemo(() => demoData || loadedData || loadedTimeline, [demoData, loadedData, loadedTimeline]);

    // Demos are hosted-only. Keep their source wired for vocabulary parity, and
    // let the hosted event logger record the demo load. The non-windowed settle
    // effect below is retained for that hosted path and for #1802; local uploads
    // record via NpeWindowedView.
    const isDemoEnabled = isServerMode;
    // Prefer RQ isLoading (isPending && isFetching) over bare isFetching so a
    // background refetch cannot pin the spinner after data is already present.
    // Scope loading and error to the enabled query so a disabled sibling cannot
    // pin the spinner or surface a stale cached error.
    const isLoading = (isNpeQueryEnabled && isLoadingNpe) || (isTimelineQueryEnabled && isLoadingTimeline);
    const fetchError = (isNpeQueryEnabled ? httpError : null) ?? (isTimelineQueryEnabled ? timelineHttpError : null);
    const hasUploadedFile = !!npeFileName || !!filepath;

    const errorCode = useMemo(() => {
        if (isLoading) {
            return NPEValidationError.OK;
        }

        return getNpeValidationErrorFromFetch(fetchError) ?? validateNpeData(npeData);
    }, [isLoading, fetchError, npeData]);

    useEffect(() => {
        if (loadedData || loadedTimeline) {
            // Has sufficient guard conditions
            // eslint-disable-next-line react-hooks/set-state-in-effect
            setSelectedDemo(null);
            setDemoData(null);
        }
    }, [loadedData, loadedTimeline]);

    const canShowView = !isLoading && errorCode === NPEValidationError.OK && npeData != null;

    useEffect(() => {
        if (isWindowedView || loadAttempt.id === null || isLoading) {
            return;
        }

        // Nothing has settled yet — do not treat a pending attempt as a parse
        // error because npeData is still empty (e.g. between beginLoadAttempt
        // and the atom write that enables a query).
        if (!isNpeQueryEnabled && !isTimelineQueryEnabled && demoData == null) {
            return;
        }

        if (canShowView) {
            loadAttempt.complete(loadAttempt.id);
        } else if (errorCode !== NPEValidationError.OK) {
            loadAttempt.fail(loadAttempt.id, errorCode, fetchError);
        }
    }, [
        canShowView,
        demoData,
        errorCode,
        fetchError,
        isLoading,
        isNpeQueryEnabled,
        isTimelineQueryEnabled,
        isWindowedView,
        loadAttempt,
    ]);

    let mainContent;
    if (isWindowedView) {
        // key on the report so a report switch fully remounts: resets the
        // selected timestep + auto-jump ref and gives fresh query observers
        // (no keepPreviousData bleed from the previous report's window). A
        // performance report's trace is another file in each report.
        const windowedViewKey =
            windowedOrigin === NpeTraceOrigin.PERFORMANCE_REPORT
                ? `${windowedOrigin}:${activePerformanceReport?.path}:${windowedFileName}`
                : `${windowedOrigin}:${windowedFileName}`;
        mainContent = (
            <NpeWindowedView
                key={windowedViewKey}
                fileName={windowedFileName}
                origin={windowedOrigin}
                loadAttempt={loadAttempt}
            />
        );
    } else if (canShowView) {
        mainContent = <NPEView npeData={npeData} />;
    } else {
        mainContent = (
            <NPEProcessingStatus
                errorCode={errorCode}
                dataVersion={npeData?.common_info?.version || null}
                isLoading={isLoading}
                hasUploadedFile={hasUploadedFile}
            />
        );
    }

    return (
        <>
            <Helmet>
                <title>NPE</title>
                <meta
                    name='description'
                    content='NPE performance estimator'
                />
            </Helmet>

            <h1 className='page-title'>NOC performance estimator</h1>
            <div className='inline-loaders'>
                {!filepath && <NPEFileLoader onUploadAccepted={handleUploadAccepted} />}

                {isDemoEnabled && (
                    <>
                        <NPEDemoSelect
                            selectedDemo={selectedDemo}
                            setSelectedDemo={setSelectedDemo}
                            setDemoData={setDemoData}
                            onDemoSelected={handleDemoSelected}
                        />
                        <br />
                    </>
                )}
            </div>

            {mainContent}
        </>
    );
};

export default NPE;
