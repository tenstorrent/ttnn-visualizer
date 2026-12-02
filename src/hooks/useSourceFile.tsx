// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { hashKey, queryOptions, useQuery, useQueryClient } from '@tanstack/react-query';
import { AxiosError } from 'axios';
import { useAtomValue } from 'jotai';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { SourceFileStatus, StackSourceOrigin } from '../definitions/StackTrace';
import { getMemoryReportRetry } from '../functions/memoryReportRequest';
import { getFolderReportId } from '../functions/reportLinks';
import { getSourceFileAvailabilityQueryKey } from '../functions/sourceFileAvailabilityQueryKey';
import { getOrCreateInstanceId } from '../libs/axiosInstance';
import { activeProfilerReportAtom, profilerReportLocationAtom } from '../store/app';
import useRemoteConnection, { StackSourceAvailability } from './useRemote';

interface UseSourceFileOptions {
    // Probe availability on mount instead of waiting for the first interaction.
    // Leave false on many-instance surfaces (virtualized lists) to avoid a burst
    // of availability requests on render.
    eager?: boolean;
}

export interface UseSourceFileResult {
    canProbeSource: boolean;
    status: SourceFileStatus;
    matchedViaRemap: boolean;
    isFetching: boolean;
    fileContents: string;
    errorDetails: string;
    resolvedPath: string | null;
    probe: () => Promise<boolean>;
    readSource: () => Promise<void>;
}

export function useSourceFile(
    filePath: string,
    sourceFileId: number | null,
    { eager = false }: UseSourceFileOptions = {},
): UseSourceFileResult {
    const { readRemoteFile, isSourceFileAvailable } = useRemoteConnection();
    const queryClient = useQueryClient();
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const profilerReportLocation = useAtomValue(profilerReportLocationAtom);
    const instanceId = getOrCreateInstanceId();
    const canProbeSource = !!filePath || sourceFileId != null;

    const [isFetching, setIsFetching] = useState(false);
    const [fileContents, setFileContents] = useState('');
    const [errorDetails, setErrorDetails] = useState('');
    const [resolvedPath, setResolvedPath] = useState<string | null>(null);
    const [probedKeyHash, setProbedKeyHash] = useState<string | null>(null);

    // Kept until a memory or performance report is next chosen, or any report uploaded.
    const availabilityQuery = useMemo(
        () =>
            queryOptions<StackSourceAvailability, AxiosError>({
                queryKey: getSourceFileAvailabilityQueryKey({
                    reportPath: activeProfilerReport?.path,
                    instanceId,
                    location: profilerReportLocation,
                    filePath,
                    sourceFileId,
                }),
                queryFn: () => isSourceFileAvailable(filePath, getFolderReportId(activeProfilerReport), sourceFileId),
                staleTime: Infinity,
                gcTime: Infinity,
                ...getMemoryReportRetry(),
            }),
        [isSourceFileAvailable, instanceId, activeProfilerReport, profilerReportLocation, filePath, sourceFileId],
    );
    const availabilityKeyHash = useMemo(() => hashKey(availabilityQuery.queryKey), [availabilityQuery]);
    // A new object each time a file is shown, so a probe it outlived never matches it again.
    const shownFileRef = useRef<{ keyHash: string } | null>({ keyHash: availabilityKeyHash });

    useEffect(() => {
        if (shownFileRef.current?.keyHash !== availabilityKeyHash) {
            shownFileRef.current = { keyHash: availabilityKeyHash };
        }

        return () => {
            shownFileRef.current = null;
        };
    }, [availabilityKeyHash]);

    const {
        data: availability,
        isError,
        fetchStatus,
    } = useQuery({ ...availabilityQuery, enabled: eager && canProbeSource });

    // A hover button shows only its own probe, so another's answer never disables it unhovered.
    const hasAsked = eager || probedKeyHash === availabilityKeyHash;
    const answer = hasAsked ? availability : undefined;
    const status = getSourceFileStatus(
        canProbeSource,
        hasAsked,
        answer?.available ?? null,
        fetchStatus === 'fetching',
        isError,
    );
    const matchedViaRemap = answer?.available === true && answer.source === StackSourceOrigin.Remapped;

    useEffect(() => {
        queueMicrotask(() => {
            setFileContents('');
            setErrorDetails('');
            setResolvedPath(null);
        });
    }, [filePath, sourceFileId]);

    const probe = useCallback(async (): Promise<boolean> => {
        if (!canProbeSource) {
            return false;
        }

        const shownFile = shownFileRef.current;
        setProbedKeyHash(availabilityKeyHash);

        try {
            const { available } = await queryClient.fetchQuery(availabilityQuery);
            // An answer about a file the button has left since, even to come back, or for a button gone, opens nothing.
            return available && shownFile?.keyHash === availabilityKeyHash && shownFileRef.current === shownFile;
        } catch {
            return false;
        }
    }, [canProbeSource, queryClient, availabilityQuery, availabilityKeyHash]);

    const readSource = useCallback(async () => {
        if (!canProbeSource || fileContents) {
            return;
        }

        setIsFetching(true);
        const { data, error, resolvedPath: readResolvedPath } = await readRemoteFile(filePath, sourceFileId);
        setErrorDetails(error || '');
        setResolvedPath(readResolvedPath);

        if (!error && data) {
            setFileContents(data);
        }

        setIsFetching(false);
    }, [canProbeSource, fileContents, readRemoteFile, filePath, sourceFileId]);

    return {
        canProbeSource,
        status,
        matchedViaRemap,
        isFetching,
        fileContents,
        errorDetails,
        resolvedPath,
        probe,
        readSource,
    };
}

function getSourceFileStatus(
    canProbeSource: boolean,
    hasAsked: boolean,
    isAvailable: boolean | null,
    isProbing: boolean,
    hasFailed: boolean,
): SourceFileStatus {
    if (!canProbeSource) {
        return SourceFileStatus.Unavailable;
    }

    if (!hasAsked) {
        return SourceFileStatus.Unknown;
    }

    if (isAvailable !== null) {
        return isAvailable ? SourceFileStatus.Available : SourceFileStatus.Unavailable;
    }

    if (isProbing) {
        return SourceFileStatus.Pending;
    }

    return hasFailed ? SourceFileStatus.Unavailable : SourceFileStatus.Unknown;
}
