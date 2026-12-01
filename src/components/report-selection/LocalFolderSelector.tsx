// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { FileInput, FormGroup, Icon, IconName, Intent } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { ChangeEvent, useMemo, useState } from 'react';

import { useQueryClient } from '@tanstack/react-query';
import { useAtom, useSetAtom, useStore } from 'jotai';
import useLocalConnection from '../../hooks/useLocal';
import {
    SettledReportKind,
    activePerformanceReportAtom,
    activeProfilerReportAtom,
    performanceReportLocationAtom,
    profilerReportLocationAtom,
    reportLinksAtom,
} from '../../store/app';
import { ConnectionStatus, ConnectionTestStates } from '../../definitions/ConnectionStatus';
import {
    ACTIVE_MEMORY_REPORT_TOAST_TITLE,
    ACTIVE_PERFORMANCE_REPORT_TOAST_TITLE,
    MEMORY_REPORT_DELETED_TOAST_TITLE,
    MEMORY_REPORT_DELETE_FAILED_TOAST_TITLE,
    MEMORY_REPORT_LOAD_FAILED_TOAST_TITLE,
    PERFORMANCE_REPORT_DELETED_TOAST_TITLE,
    PERFORMANCE_REPORT_DELETE_FAILED_TOAST_TITLE,
    PERFORMANCE_REPORT_LOAD_FAILED_TOAST_TITLE,
} from '../../definitions/notifyActiveReport';
import createToastNotification from '../../functions/createToastNotification';
import { ToastType } from '../../definitions/ToastType';
import getResponseError from '../../functions/getResponseError';
import getUploadSizeLimitError from '../../functions/getUploadSizeLimitError';
import isDirectReportMode from '../../functions/isDirectReportMode';
import {
    PERFORMANCE_FOLDER_QUERY_KEY,
    PROFILER_FOLDER_QUERY_KEY,
    deletePerformance,
    deleteProfiler,
    dropReportCaches,
    refreshLocalComparisonReport,
    refreshReportCaches,
    updateInstance,
    usePerfFolderList,
    useReportFolderList,
} from '../../hooks/useAPI';
import { useActivatingReport } from '../../hooks/useActivatingReport';
import { useReportLinkBadgeRuns } from '../../hooks/useReportLinkBadgeRuns';
import { getFolderReportId, removeReportLinksFor } from '../../functions/reportLinks';
import { ReportLinkRole } from '../../definitions/ReportLinks';
import LocalFolderPicker from './LocalFolderPicker';
import { ReportFolder, ReportLocation } from '../../definitions/Reports';
import {
    createDataIntegrityWarning,
    hasBeenNormalised,
    normaliseReportFolder,
} from '../../functions/validateReportFolder';
import { TEST_IDS } from '../../definitions/TestIds';
import { ReportKind, ReportLoadFailureReason, ReportSource } from '../../definitions/EventLogEvent';
import {
    getLocalFolderReportSource,
    getReportLoadFailureReason,
    recordReportLoadFailed,
} from '../../functions/reportLoadEvents';
import { useMarkReportLoadPending } from '../../hooks/useReportLoadSettlement';

const ICON_MAP: Record<ConnectionTestStates, IconName> = {
    [ConnectionTestStates.IDLE]: IconNames.DOT,
    [ConnectionTestStates.PROGRESS]: IconNames.DOT,
    [ConnectionTestStates.FAILED]: IconNames.CROSS,
    [ConnectionTestStates.OK]: IconNames.TICK,
    [ConnectionTestStates.WARNING]: IconNames.WARNING_SIGN,
};

const INTENT_MAP: Record<ConnectionTestStates, Intent> = {
    [ConnectionTestStates.IDLE]: Intent.NONE,
    [ConnectionTestStates.PROGRESS]: Intent.WARNING,
    [ConnectionTestStates.FAILED]: Intent.DANGER,
    [ConnectionTestStates.OK]: Intent.SUCCESS,
    [ConnectionTestStates.WARNING]: Intent.WARNING,
};

const connectionOkStatus: ConnectionStatus = {
    status: ConnectionTestStates.OK,
    message: 'Files uploaded successfully',
};

const invalidReportStatus: ConnectionStatus = {
    status: ConnectionTestStates.FAILED,
    message: 'Selected directory does not contain a valid report',
};

const invalidProfilerStatus: ConnectionStatus = {
    status: ConnectionTestStates.FAILED,
    message: 'Selected directory does not contain a valid report',
};

const directoryErrorStatus: ConnectionStatus = {
    status: ConnectionTestStates.FAILED,
    message: 'Selected directory does not contain a valid report',
};

const CHOOSE_DIRECTORY_LABEL = 'Choose directory...';

/**
 * Whether the local folder at `path` is the report already active. Choosing it again keeps its
 * cached reads rather than dropping them and asking the server for the whole report a second
 * time. A failed upload into it is the opposite case: see `dropAfterFailedUpload`.
 */
const isActiveLocalReport = (active: ReportFolder | null, location: ReportLocation | null, path: string) =>
    active?.path === path && location === ReportLocation.LOCAL;

/** The parts a report delete differs by; the sequence around them is identical for both kinds. */
interface DeleteReportOptions {
    sendDelete: (reportPath: string) => Promise<unknown>;
    folderQueryKey: string;
    failedTitle: string;
    deletedTitle: string;
    linkRole: ReportLinkRole;
    isActive: boolean;
    clearActive: () => void;
}

const LocalFolderOptions = () => {
    const queryClient = useQueryClient();
    const jotaiStore = useStore();
    const [profilerReportLocation, setProfilerReportLocation] = useAtom(profilerReportLocationAtom);
    const [performanceReportLocation, setPerformanceReportLocation] = useAtom(performanceReportLocationAtom);
    const [activeProfilerReport, setActiveProfilerReport] = useAtom(activeProfilerReportAtom);
    const [activePerformanceReport, setActivePerformanceReport] = useAtom(activePerformanceReportAtom);
    const { isActivatingReport, withActivatingReport } = useActivatingReport();
    const setReportLinks = useSetAtom(reportLinksAtom);

    const {
        uploadLocalFolder,
        uploadLocalPerformanceFolder,
        checkRequiredReportFiles,
        checkRequiredPerformanceFiles,
        filterReportFiles,
    } = useLocalConnection();
    const { data: perfFolderList } = usePerfFolderList();
    const { data: reportFolderList } = useReportFolderList();

    const markReportLoadPending = useMarkReportLoadPending();

    const [profilerFolder, setProfilerFolder] = useState<ConnectionStatus | undefined>();
    const [isUploadingReport, setIsUploadingReport] = useState(false);
    const [isUploadingPerformance, setIsPerformanceUploading] = useState(false);
    const [profilerUploadLabel, setProfilerUploadLabel] = useState(CHOOSE_DIRECTORY_LABEL);
    const [performanceFolder, setPerformanceFolder] = useState<ConnectionStatus | undefined>();
    const [performanceDataUploadLabel, setPerformanceDataUploadLabel] = useState(CHOOSE_DIRECTORY_LABEL);

    const isProfilerLocal = profilerReportLocation === ReportLocation.LOCAL;
    const isPerformanceLocal = performanceReportLocation === ReportLocation.LOCAL;

    const folderPickerValue = useMemo(
        () =>
            activeProfilerReport &&
            reportFolderList?.some((folder: ReportFolder) => folder.path.includes(activeProfilerReport.path)) &&
            isProfilerLocal
                ? activeProfilerReport.path
                : null,
        [activeProfilerReport, reportFolderList, isProfilerLocal],
    );

    const perfFolderPickerValue = useMemo(
        () =>
            activePerformanceReport &&
            perfFolderList?.some((folder: ReportFolder) => folder.path.includes(activePerformanceReport.path)) &&
            isPerformanceLocal
                ? activePerformanceReport.path
                : null,
        [activePerformanceReport, perfFolderList, isPerformanceLocal],
    );

    const { linkedPerfRuns, unlinkedPerfRuns, linkedProfilerReportRuns, unlinkedProfilerReportRuns } =
        useReportLinkBadgeRuns();

    const activateLocalReport = async (
        kind: ReportKind,
        folder: ReportFolder,
        failedTitle: string,
        action: () => Promise<void>,
    ) => {
        try {
            await withActivatingReport(action);
        } catch (err: unknown) {
            createToastNotification(failedTitle, getResponseError(err), ToastType.ERROR);
            recordReportLoadFailed(kind, getReportLoadFailureReason(err));
        }
    };

    /**
     * A failed upload leaves the active report's cache alone, unless it went into the active
     * report's own folder: locally an upload lands under its folder name, so it may have
     * overwritten some of that report's files before it was refused, or its refusal removed
     * them. The cache would then answer from the files that were there before, so it is asked
     * again in place: the report stays active, and its mounted readers must hear of it. A
     * performance upload may have done the same to a local comparison of that name.
     *
     * Read from the store rather than this render: another report may have been chosen
     * while the upload ran, and it is the report active when it fails that is at stake.
     */
    const refreshAfterFailedUpload = (kind: SettledReportKind, files: FileList) => {
        const folderName = getFolderName(files);
        const [active, location] =
            kind === ReportKind.PROFILER
                ? [jotaiStore.get(activeProfilerReportAtom), jotaiStore.get(profilerReportLocationAtom)]
                : [jotaiStore.get(activePerformanceReportAtom), jotaiStore.get(performanceReportLocationAtom)];

        if (isActiveLocalReport(active, location, folderName)) {
            refreshReportCaches(queryClient, kind);
        }

        if (kind === ReportKind.PERFORMANCE) {
            refreshLocalComparisonReport(queryClient, folderName);
        }
    };

    const handleReportDirectoryOpen = async (e: ChangeEvent<HTMLInputElement>) => {
        if (!e.target.files?.length) {
            return;
        }

        const { files: unfilteredFiles } = e.target;
        const files = filterReportFiles(unfilteredFiles);

        if (!checkRequiredReportFiles(files)) {
            setProfilerFolder(invalidReportStatus);
            recordReportLoadFailed(ReportKind.PROFILER, ReportLoadFailureReason.MISSING_FILE);
            return;
        }

        const uploadSizeLimitError = getUploadSizeLimitError(files);
        if (uploadSizeLimitError) {
            setProfilerFolder({ status: ConnectionTestStates.FAILED, message: uploadSizeLimitError });
            recordReportLoadFailed(ReportKind.PROFILER, ReportLoadFailureReason.TOO_LARGE);
            return;
        }

        setIsUploadingReport(true);
        setProfilerUploadLabel(`${files.length} files selected.`);

        try {
            const response = await uploadLocalFolder(files);

            if (response?.data?.status != null && response.data.status !== ConnectionTestStates.OK) {
                setProfilerFolder(invalidReportStatus);
                recordReportLoadFailed(ReportKind.PROFILER, ReportLoadFailureReason.MISSING_FILE);
                refreshAfterFailedUpload(ReportKind.PROFILER, files);
                return;
            }

            setProfilerUploadLabel(`${files.length} files uploaded`);
            response.data = normaliseReportFolder(response.data);

            if (hasBeenNormalised(response?.data)) {
                createDataIntegrityWarning(response.data);
            }

            const updatedReport = {
                path: response.data.path,
                reportName: response.data.reportName,
            };

            // Dropped before activating, as a remote choice does: dropping after would throw away
            // the reads the pending marker starts, and ask the server for both a second time
            dropReportCaches(queryClient, ReportKind.PROFILER);
            setActiveProfilerReport(updatedReport);
            markReportLoadPending(ReportKind.PROFILER, updatedReport.path, ReportSource.UPLOAD);
            createToastNotification(ACTIVE_MEMORY_REPORT_TOAST_TITLE, updatedReport.reportName, ToastType.SUCCESS);
            setProfilerReportLocation(ReportLocation.LOCAL);
            setProfilerFolder(connectionOkStatus);
        } catch (err: unknown) {
            const message = getResponseError(err, 'Unable to upload selected directory');
            setProfilerFolder({ status: ConnectionTestStates.FAILED, message });
            recordReportLoadFailed(ReportKind.PROFILER, getReportLoadFailureReason(err));
            refreshAfterFailedUpload(ReportKind.PROFILER, files);
        } finally {
            setIsUploadingReport(false);
        }
    };

    const handlePerformanceDirectoryOpen = async (e: ChangeEvent<HTMLInputElement>) => {
        if (!e.target.files?.length) {
            return;
        }

        const { files: unfilteredFiles } = e.target;
        const files = filterReportFiles(unfilteredFiles);

        if (!checkRequiredPerformanceFiles(files)) {
            setPerformanceFolder(invalidProfilerStatus);
            recordReportLoadFailed(ReportKind.PERFORMANCE, ReportLoadFailureReason.MISSING_FILE);
            return;
        }

        const uploadSizeLimitError = getUploadSizeLimitError(files);
        if (uploadSizeLimitError) {
            setPerformanceFolder({ status: ConnectionTestStates.FAILED, message: uploadSizeLimitError });
            recordReportLoadFailed(ReportKind.PERFORMANCE, ReportLoadFailureReason.TOO_LARGE);
            return;
        }

        setIsPerformanceUploading(true);
        setPerformanceDataUploadLabel(`${files.length} files selected`);

        try {
            const response = await uploadLocalPerformanceFolder(files);

            if (response?.data?.status !== ConnectionTestStates.OK) {
                setPerformanceFolder(directoryErrorStatus);
                recordReportLoadFailed(ReportKind.PERFORMANCE, ReportLoadFailureReason.MISSING_FILE);
                refreshAfterFailedUpload(ReportKind.PERFORMANCE, files);
            } else {
                const fileName = getFolderName(files);
                setPerformanceDataUploadLabel(`${files.length} files uploaded`);
                // Dropped before activating, as a memory upload is
                dropReportCaches(queryClient, ReportKind.PERFORMANCE);
                setPerformanceReportLocation(ReportLocation.LOCAL);
                setActivePerformanceReport({ path: fileName, reportName: fileName });
                markReportLoadPending(ReportKind.PERFORMANCE, fileName, ReportSource.UPLOAD);
                createToastNotification(ACTIVE_PERFORMANCE_REPORT_TOAST_TITLE, fileName, ToastType.SUCCESS);
                setPerformanceFolder(connectionOkStatus);
            }
        } catch (err: unknown) {
            const message = getResponseError(err, 'Unable to upload selected directory');
            setPerformanceFolder({ status: ConnectionTestStates.FAILED, message });
            recordReportLoadFailed(ReportKind.PERFORMANCE, getReportLoadFailureReason(err));
            refreshAfterFailedUpload(ReportKind.PERFORMANCE, files);
        } finally {
            setIsPerformanceUploading(false);
        }
    };

    const handleSelectProfiler = async (folder: ReportFolder) => {
        await activateLocalReport(ReportKind.PROFILER, folder, MEMORY_REPORT_LOAD_FAILED_TOAST_TITLE, async () => {
            // Backend handles updating only the specific parts of active_report
            await updateInstance({
                active_report: { profiler_name: folder.path, profiler_location: ReportLocation.LOCAL },
            });

            if (hasBeenNormalised(folder)) {
                createDataIntegrityWarning(folder);
            }

            if (!isActiveLocalReport(activeProfilerReport, profilerReportLocation, folder.path)) {
                dropReportCaches(queryClient, ReportKind.PROFILER);
            }

            createToastNotification(ACTIVE_MEMORY_REPORT_TOAST_TITLE, folder.reportName ?? '', ToastType.SUCCESS);
            setActiveProfilerReport(folder);
            markReportLoadPending(ReportKind.PROFILER, folder.path, getLocalFolderReportSource(folder));
            setProfilerReportLocation(ReportLocation.LOCAL);
        });
    };

    const deleteReport = async (folder: ReportFolder, options: DeleteReportOptions) => {
        try {
            await options.sendDelete(folder.path);
        } catch (err: unknown) {
            createToastNotification(options.failedTitle, getResponseError(err), ToastType.ERROR);
            return;
        }

        setReportLinks((links) => removeReportLinksFor(links, options.linkRole, getFolderReportId(folder)));

        // In the same batch as the prune: while the report stays active, a comparison that
        // settles during the refresh below would have the recorder write the pair back.
        if (options.isActive) {
            options.clearActive();
        }

        await queryClient.invalidateQueries({ queryKey: [options.folderQueryKey] });

        createToastNotification(options.deletedTitle, folder.reportName, ToastType.INFO);
    };

    const handleDeleteProfiler = (folder: ReportFolder) =>
        deleteReport(folder, {
            sendDelete: deleteProfiler,
            folderQueryKey: PROFILER_FOLDER_QUERY_KEY,
            failedTitle: MEMORY_REPORT_DELETE_FAILED_TOAST_TITLE,
            deletedTitle: MEMORY_REPORT_DELETED_TOAST_TITLE,
            linkRole: ReportLinkRole.PROFILER,
            isActive: activeProfilerReport?.path === folder.path,
            clearActive: () => {
                // Its report is gone, so nothing will read its cached data again
                dropReportCaches(queryClient, ReportKind.PROFILER);
                setActiveProfilerReport(null);
                setProfilerUploadLabel(CHOOSE_DIRECTORY_LABEL);
                setProfilerFolder(undefined);
            },
        });

    const handleSelectPerformance = async (folder: ReportFolder) => {
        await activateLocalReport(
            ReportKind.PERFORMANCE,
            folder,
            PERFORMANCE_REPORT_LOAD_FAILED_TOAST_TITLE,
            async () => {
                // Backend handles updating only the specific parts of active_report
                await updateInstance({
                    active_report: { performance_name: folder.path, performance_location: ReportLocation.LOCAL },
                });

                // A list pick leaves every folder's files as they were, so the comparisons still hold
                if (!isActiveLocalReport(activePerformanceReport, performanceReportLocation, folder.path)) {
                    dropReportCaches(queryClient, ReportKind.PERFORMANCE, { keepComparisons: true });
                }

                createToastNotification(ACTIVE_PERFORMANCE_REPORT_TOAST_TITLE, folder.reportName, ToastType.SUCCESS);
                setActivePerformanceReport(folder);
                markReportLoadPending(ReportKind.PERFORMANCE, folder.path, getLocalFolderReportSource(folder));
                setPerformanceReportLocation(ReportLocation.LOCAL);
            },
        );
    };

    const handleDeletePerformance = (folder: ReportFolder) =>
        deleteReport(folder, {
            sendDelete: deletePerformance,
            folderQueryKey: PERFORMANCE_FOLDER_QUERY_KEY,
            failedTitle: PERFORMANCE_REPORT_DELETE_FAILED_TOAST_TITLE,
            deletedTitle: PERFORMANCE_REPORT_DELETED_TOAST_TITLE,
            linkRole: ReportLinkRole.PERFORMANCE,
            isActive: activePerformanceReport?.path === folder.path,
            clearActive: () => {
                // Its report is gone, so nothing will read its cached data again
                dropReportCaches(queryClient, ReportKind.PERFORMANCE);
                setActivePerformanceReport(null);
                setPerformanceDataUploadLabel(CHOOSE_DIRECTORY_LABEL);
                setPerformanceFolder(undefined);
            },
        });

    return (
        <>
            <FormGroup
                className='form-group'
                label={<h3 className='label'>Memory report</h3>}
                subLabel='Select a memory report'
            >
                <LocalFolderPicker
                    items={reportFolderList}
                    value={isProfilerLocal ? folderPickerValue : null}
                    valueLabel={activeProfilerReport?.reportName ?? null}
                    handleSelect={handleSelectProfiler}
                    handleDelete={handleDeleteProfiler}
                    loading={isActivatingReport}
                    linkedRuns={linkedProfilerReportRuns}
                    unlinkedRuns={unlinkedProfilerReportRuns}
                    showReportName
                />
            </FormGroup>

            {!isDirectReportMode() && (
                <FormGroup subLabel='Upload a local memory report'>
                    <div className='form-container'>
                        <FileInput
                            id='local-upload'
                            onInputChange={handleReportDirectoryOpen}
                            text={profilerUploadLabel}
                            inputProps={{
                                // @ts-expect-error 'directory' (needed for Safari) and 'webkitdirectory' - TypeScript’s DOM types do not include non-standard attributes
                                directory: '',
                                webkitdirectory: '',
                                multiple: true,
                                'data-testid': TEST_IDS.LOCAL_PROFILER_UPLOAD,
                            }}
                        />

                        {profilerFolder && !isUploadingReport && (
                            <div
                                className='folder-upload-status'
                                data-testid={TEST_IDS.LOCAL_PROFILER_STATUS}
                            >
                                <Icon
                                    icon={ICON_MAP[profilerFolder.status]}
                                    size={20}
                                    intent={INTENT_MAP[profilerFolder.status]}
                                />

                                <span className='message'>{profilerFolder.message}</span>
                            </div>
                        )}
                    </div>
                </FormGroup>
            )}
            <FormGroup
                className='form-group'
                label={<h3 className='label'>Performance report</h3>}
                subLabel='Select a performance report'
            >
                <LocalFolderPicker
                    items={perfFolderList}
                    value={isPerformanceLocal ? perfFolderPickerValue : null}
                    valueLabel={activePerformanceReport?.reportName ?? null}
                    handleSelect={handleSelectPerformance}
                    handleDelete={handleDeletePerformance}
                    loading={isActivatingReport}
                    linkedRuns={linkedPerfRuns}
                    unlinkedRuns={unlinkedPerfRuns}
                />
            </FormGroup>

            {!isDirectReportMode() && (
                <FormGroup subLabel='Upload a local performance report'>
                    <div className='form-container'>
                        <FileInput
                            id='local-performance-upload'
                            onInputChange={handlePerformanceDirectoryOpen}
                            text={performanceDataUploadLabel}
                            inputProps={{
                                // @ts-expect-error 'directory' (needed for Safari) and 'webkitdirectory' - TypeScript’s DOM types do not include non-standard attributes
                                directory: '',
                                webkitdirectory: '',
                                multiple: true,
                                'data-testid': TEST_IDS.LOCAL_PERFORMANCE_UPLOAD,
                            }}
                        />

                        {performanceFolder && !isUploadingPerformance && (
                            <div
                                className='folder-upload-status'
                                data-testid={TEST_IDS.LOCAL_PERFORMANCE_STATUS}
                            >
                                <Icon
                                    icon={ICON_MAP[performanceFolder.status]}
                                    size={20}
                                    intent={INTENT_MAP[performanceFolder.status]}
                                />

                                <span className='message'>{performanceFolder.message}</span>
                            </div>
                        )}
                    </div>
                </FormGroup>
            )}
        </>
    );
};

const getFolderName = (files: FileList) => files[0].webkitRelativePath.split('/')[0];

export default LocalFolderOptions;
