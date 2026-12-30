// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import axios, { AxiosError, AxiosRequestConfig } from 'axios';
import {
    QueryClient,
    QueryFilters,
    QueryKey,
    QueryStatus,
    UseQueryOptions,
    UseQueryResult,
    keepPreviousData,
    queryOptions,
    useQueries,
    useQuery,
    useQueryClient,
} from '@tanstack/react-query';
import { useEffect, useMemo } from 'react';
import { useAtomValue } from 'jotai';
import { NumberRange } from '@blueprintjs/core';
import Ajv from 'ajv';
import axiosInstance, { getOrCreateInstanceId } from '../libs/axiosInstance';
import {
    Buffer,
    BufferChunk,
    BufferData,
    BuffersByOperation,
    DeviceInfo,
    Instance,
    OperationArgument,
    OperationDescription,
    OperationDetailsData,
    OperationRecord,
    OperationRecordsResponse,
    OperationSummariesResponse,
    OperationSummary,
    ReportError,
    ReportMetadataResponse,
    ReportSourceFiles,
    SourceFileResponse,
    Tensor,
    defaultBuffer,
    defaultOperation,
} from '../model/APIData';
import { BufferType } from '../model/BufferType';
import { summariseOperationBuffers } from '../functions/summariseOperationBuffers';
import { withParsedMemoryConfig } from '../functions/parseMemoryConfig';
import getServerConfig from '../functions/getServerConfig';
import { PerfTableRow } from '../model/PerfTable';
import { DeviceOperationMapping, DeviceOperationOrderCandidates, OpPerfLink } from '../model/DeviceOperationMapping';
import { matchDeviceOperationOrdersToPerf } from '../functions/deviceOperationMatching';
import { getDeviceRowOpIds } from '../functions/deviceRowOpIds';
import { getOpIdByPerfId } from '../functions/enrichPerfRowData';
import memoiseLatest from '../functions/memoiseLatest';
import sumLinkedReportDeviceTimeUs from '../functions/linkedReportDeviceTime';
import getRunAllocations from '../functions/getRunAllocations';
import {
    PerformanceReportParams,
    getDeviceMetaQueryKey,
    getLinkedPerformanceReportParams,
    getPerformanceComparisonReportQueryKey,
    getPerformanceCountersQueryKey,
    getPerformanceReportQueryKey,
    toBackendStackedGroupBy,
} from '../functions/performanceReportQueryKey';
import { OperationHardwareCounters } from '../model/HardwareCounters';
import { L1PressureResult } from '../model/L1Pressure';
import { L1PeakResponse, L1PeakResponsePayload } from '../model/L1PeakDecomposition';
import { toL1PeakResponse } from '../functions/l1PeakResponse';
import { buildL1PressureResult } from '../functions/l1Pressure';
import { normaliseL1BankCount } from '../functions/bufferFootprints';
import { StackedPerfRow } from '../definitions/StackedPerfTable';
import { getDeviceOperationNames } from '../functions/linkableDeviceOperations';
import { normalizeBufferPagesResponse } from '../functions/normalizeBufferPagesResponse';
import { filterByOperationRange, isInOperationRange } from '../functions/filterByOperationRange';
import {
    SettledReportKind,
    activeMlirJsonAtom,
    activeNpeOpTraceAtom,
    activePerformanceReportAtom,
    activePerformanceReportFolderNameAtom,
    activeProfilerReportAtom,
    comparisonPerformanceReportDirectoryAtom,
    comparisonPerformanceReportListAtom,
    filterBySignpostAtom,
    hideHostOpsAtom,
    mergeDevicesAtom,
    performanceReportLocationAtom,
    selectedOperationRangeAtom,
    stackedGroupByAtom,
    tracingModeAtom,
} from '../store/app';
import { DeviceArchitecture } from '../definitions/DeviceArchitecture';
import { findBakedChipDesign, getBakedChipDesigns, getChipDesign } from '../functions/getChipDesign';
import { stringToArchitecture } from '../functions/stringToArchitecture';
import { parseReportedGrid, parseSocDescriptorOverride } from '../functions/socDescriptorOverride';
import { describeBakedGrids, formatGridSize } from '../functions/formatting';
import { NPEData, NPEManifestEntry, NpeSummary, NpeWindow } from '../model/NPEModel';
import { GraphBundle } from '../model/MLIRJsonModel';
import { MLIR_QUERY_KEY } from '../definitions/MLIRData';
import { ChipDesign, ClusterModel, ClusterTopology, MeshData, MeshDescriptorResponse } from '../model/ClusterModel';
import {
    PerRankInput,
    looksLikeRankedDescriptor,
    pickMeshDocForRank,
    stitchClusterTopology,
} from '../functions/clusterTopology';
import npeManifestSchema from '../schemas/npe-manifest.schema.json';
import { getErroredReportFolderLabel, normaliseReportFolder } from '../functions/validateReportFolder';
import { Signpost } from '../model/Signpost';
import { TensorsByOperationByAddress } from '../model/BufferSummary';
import { ActiveReportFingerprints, ActiveReportRuns } from '../model/ReportLinks';
import { getFolderReportId, getReportId } from '../functions/reportLinks';
import { fetchMemoryReportData, getMemoryReportRetry, isReportChangedError } from '../functions/memoryReportRequest';
import { ReportLinkRole } from '../definitions/ReportLinks';
import { ReportKind } from '../definitions/EventLogEvent';
import {
    ALLOCATION_FAILURES_QUERY_KEY,
    ALL_BUFFERS_QUERY_KEY,
    BUFFERS_BY_OPERATION_QUERY_KEY,
    BUFFER_CHUNKS_QUERY_KEY,
    CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY,
    CLUSTER_DESCRIPTION_QUERY_KEY,
    CLUSTER_TOPOLOGY_QUERY_KEY,
    DEVICES_QUERY_KEY,
    DEVICE_META_QUERY_KEY,
    DRAM_FALLBACKS_QUERY_KEY,
    L1_PEAK_QUERY_KEY,
    MEMORY_REPORT_QUERY_KEYS,
    NPE_MANIFEST_QUERY_KEY,
    NPE_PERFORMANCE_SUMMARY_QUERY_KEY,
    NPE_PERFORMANCE_WINDOW_QUERY_KEY,
    NPE_TIMELINE_QUERY_KEY,
    OPERATIONS_QUERY_KEY,
    OPERATION_BUFFERS_QUERY_KEY,
    OPERATION_DETAIL_QUERY_KEY,
    OPERATION_RECORDS_QUERY_KEY,
    OPERATION_SUMMARIES_QUERY_KEY,
    PERFORMANCE_COMPARISON_CANDIDATES_QUERY_KEY,
    PERFORMANCE_COMPARISON_REPORT_QUERY_KEY,
    PERFORMANCE_REPORT_QUERY_KEYS,
    REPORT_ERRORS_QUERY_KEY,
    REPORT_FINGERPRINTS_QUERY_KEY,
    REPORT_METADATA_QUERY_KEY,
    REPORT_SOURCE_FILES_QUERY_KEY,
    TENSORS_QUERY_KEY,
} from '../definitions/ReportQueryKeys';
import { L1_DEFAULT_MEMORY_SIZE } from '../definitions/L1MemorySize';
import {
    NPE_QUERY_KEY,
    NPE_SUMMARY_QUERY_KEY,
    NPE_WINDOW_QUERY_KEY,
    NpeClientErrorKind,
    NpeTraceOrigin,
} from '../definitions/NPEData';
import Endpoints from '../definitions/Endpoints';
import { ReportFolder, ReportLocation, SINGLE_HOST_WORLD_SIZE } from '../definitions/Reports';
import { PerfComparisonCandidates } from '../model/Reports';
import { RemoteFolder } from '../model/RemoteConnection';
import createToastNotification from '../functions/createToastNotification';
import { ToastType } from '../definitions/ToastType';
import {
    buildLateDeallocationReports,
    buildTensorsByOperationByAddress,
    getUniqueBuffersByOperation,
} from '../functions/lateDeallocation';
import { processInputsOutputs } from '../functions/processMemoryAllocations';
import { SemVer, semverParse } from '../functions/semverParse';
import { parseNpeAxiosResponseData } from '../functions/parseNpeAxiosResponseData';
import { convertLinkDemand } from '../functions/npeLinkDemand';
import { throwNpeClientAxiosError } from '../functions/throwNpeClientAxiosError';
import validateNpeSummary from '../functions/validateNpeSummary';
import validateNpeWindow from '../functions/validateNpeWindow';
import { comparisonReportAxiosError } from '../functions/comparisonReportAxiosError';
import { getPerformanceIdRange } from '../functions/numericExtent';
import { formatFrameLabel, getOperationFileIdentifier } from '../functions/stackTraceSource';
import { toAllocationFailureDetail, toDramFallback } from '../functions/failureResponses';
import { AllocationFailureDetail, AllocationFailureResponseEntry } from '../model/AllocationFailure';
import { DramFallback, DramFallbackResponseEntry } from '../model/DramFallback';
import { CircularBufferAllocationResponseEntry } from '../model/AllocationSizes';
import {
    getSourceFileAvailabilityReportKey,
    resetSourceFileAvailability,
} from '../functions/sourceFileAvailabilityQueryKey';

const EMPTY_PERF_RETURN = { report: [], stacked_report: [], signposts: [] };

/**
 * Normalises device_operations nodes coming from the backend.
 *
 * Older report databases stored the node identifier under `counter` while
 * the frontend (and newer backends) expect `id`. Rather than transforming
 * the JSON on the server, we intercept the response here and rewrite any
 * `counter` field to `id`. Nodes that already expose `id` are left alone.
 *
 * Mutates the passed array in place for performance — these arrays can be
 * very large and are consumed immediately by the hooks below.
 *
 * Mirrored as `_node_id` in `backend/ttnn_visualizer/agent/circular_buffers.py`. #2185
 */
const updateDeviceOperationId = (nodes: unknown): void => {
    if (!Array.isArray(nodes)) {
        return;
    }
    for (const node of nodes) {
        if (node && typeof node === 'object' && 'counter' in node) {
            const typedNode = node as Record<string, unknown>;
            if (!('id' in typedNode) || typedNode.id === undefined) {
                typedNode.id = typedNode.counter;
            }
            delete typedNode.counter;
        }
    }
};

export const fetchInstance = async (): Promise<Instance | null> => {
    const response = await axiosInstance.get<Instance>(Endpoints.INSTANCE);
    return response?.data ?? null;
};

export const updateInstance = async (payload: Partial<Instance>): Promise<Instance | null> => {
    const response = await axiosInstance.put<Instance>(Endpoints.INSTANCE, payload);
    return response?.data ?? null;
};

export const fetchBufferChunks = async (
    reportId: string | null,
    operationId: number,
    address?: number | string,
    bufferType?: BufferType,
): Promise<BufferChunk[]> => {
    const data = await fetchMemoryReportData<unknown[]>(Endpoints.BUFFER_PAGES, reportId, {
        params: {
            operation_id: operationId,
            address,
            buffer_type: bufferType,
        },
    });

    return normalizeBufferPagesResponse(data ?? []);
};

const fetchOperationDetails = async (reportId: string | null, id: number | null): Promise<OperationDetailsData> => {
    if (id === null) {
        return defaultOperation;
    }

    const operationDetails = await fetchMemoryReportData<OperationDetailsData>(
        `${Endpoints.OPERATIONS_LIST}/${id}`,
        reportId,
        {
            maxRedirects: 1,
        },
    );

    updateDeviceOperationId(operationDetails.device_operations);

    return {
        ...operationDetails,
        operationFileIdentifier: getOperationFileIdentifier(operationDetails.stack_trace),
    };
};

/** The fields `normaliseOperationTensors` reads and writes, which the full list and records share. */
type NormalisableOperation = Pick<OperationRecord, 'id' | 'name' | 'operationFileIdentifier' | 'inputs' | 'outputs'> & {
    arguments: OperationArgument[];
};

/**
 * Each operation with its output tensors stamped with the producing operation's label and shared
 * with the later inputs that read them, and its arguments' memory configs parsed. Every
 * `operationFileIdentifier` must be set first. The whole list and the records both go through
 * it, so the two read the same tensors and arguments. #2460
 */
const normaliseOperationTensors = <T extends NormalisableOperation>(
    operations: T[],
    stampOutput: (operation: T) => Partial<Tensor> = () => ({}),
): T[] => {
    const tensorList: Map<number, Tensor> = new Map<number, Tensor>();

    return operations.map((operation) => {
        const outputs = operation.outputs.map((tensor) => {
            const tensorWithMetadata = {
                ...tensor,
                ...stampOutput(operation),
                operationIdentifier: [`${operation.id} ${operation.name}`, operation.operationFileIdentifier]
                    .filter(Boolean)
                    .join(' '),
            };

            tensorList.set(tensor.id, tensorWithMetadata);

            return { ...tensorWithMetadata, io: 'output' };
        });

        const inputs = operation.inputs.map((tensor) => {
            const cachedTensor = tensorList.get(tensor.id);

            if (cachedTensor) {
                return { ...cachedTensor, io: 'input' };
            }

            return { ...tensor, io: 'input' };
        });

        return {
            ...operation,
            outputs,
            inputs,
            arguments: operation.arguments.map(withParsedMemoryConfig),
        };
    });
};

const fetchOperations = async (reportId: string | null): Promise<OperationDescription[]> => {
    const operationList = await fetchMemoryReportData<OperationDescription[]>(Endpoints.OPERATIONS_LIST, reportId);

    for (const operation of operationList) {
        updateDeviceOperationId(operation.device_operations);
        operation.operationFileIdentifier = getOperationFileIdentifier(operation.stack_trace);
    }

    return normaliseOperationTensors(operationList, (operation) => ({ producerOperation: operation })).map(
        (operation) =>
            ({
                ...operation,
                deviceOperationNameList: getDeviceOperationNames(operation.device_operations),
                processedConnections: processInputsOutputs(operation.device_operations),
            }) as OperationDescription,
    );
};

/**
 * The operations of a paged envelope the server sends as one page until #1574. A body that is not
 * an envelope (a truncated or unparsed response) is refused with a clear error, as is a paged one:
 * its first page read as the whole report would drop every later operation.
 */
const readSinglePage = <T,>(endpoint: string, response: unknown): T[] => {
    const envelope = response as Partial<{ operations: T[]; has_more: boolean; total_count: number }> | null;

    if (!envelope || typeof envelope !== 'object' || !Array.isArray(envelope.operations)) {
        throw new AxiosError(`${endpoint} sent ${typeof response} where a page of operations was expected`);
    }

    if (envelope.has_more) {
        throw new AxiosError(
            `${endpoint} sent ${envelope.operations.length} of ${envelope.total_count} operations ` +
                'as a page, which the app does not follow yet',
        );
    }

    return envelope.operations;
};

/**
 * Every operation's record, read through `readSinglePage` as the summaries are. The label is
 * formatted from the call site, as
 * `getOperationFileIdentifier` formats it from the trace's frame 0. #2460
 */
const fetchOperationRecords = async (reportId: string | null): Promise<OperationRecord[]> => {
    const operations = readSinglePage<OperationRecord>(
        Endpoints.OPERATION_RECORDS,
        await fetchMemoryReportData<OperationRecordsResponse>(Endpoints.OPERATION_RECORDS, reportId),
    );

    for (const operation of operations) {
        operation.operationFileIdentifier = operation.call_site ? formatFrameLabel(operation.call_site) : '';
    }

    return normaliseOperationTensors(operations);
};

/** What `useOperationRecords` and `useTensors` both read the records through, so they share one request. */
const operationRecordsQueryOptions = (activeProfilerReport: ReportFolder | null) => ({
    queryFn: () =>
        activeProfilerReport !== null
            ? fetchOperationRecords(getFolderReportId(activeProfilerReport))
            : Promise.resolve([] as OperationRecord[]),
    queryKey: [OPERATION_RECORDS_QUERY_KEY, activeProfilerReport?.path],
    ...getMemoryReportRetry(),
    staleTime: Infinity,
});

const fetchBuffersByOperation = async (
    reportId: string | null,
    bufferType: BufferType | null,
): Promise<BuffersByOperation[]> => {
    const params = {
        buffer_type: bufferType,
    };

    return fetchMemoryReportData<BuffersByOperation[]>(Endpoints.OPERATION_BUFFERS, reportId, {
        params,
    });
};

const fetchAllBuffers = async (reportId: string | null, bufferType: BufferType | null): Promise<Buffer[]> => {
    const params = {
        buffer_type: bufferType,
    };

    return fetchMemoryReportData<Buffer[]>(Endpoints.BUFFERS_LIST, reportId, {
        params,
    });
};

const useGetAllBuffers = (bufferType: BufferType | null) => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);

    return useQuery<Buffer[], AxiosError>({
        queryFn: () => fetchAllBuffers(getFolderReportId(activeProfilerReport), bufferType),
        queryKey: [ALL_BUFFERS_QUERY_KEY, bufferType, activeProfilerReport?.path],
        ...getMemoryReportRetry(3),
        staleTime: Infinity,
    });
};

export const useGetUniqueDeviceOperationsList = (): string[] => {
    const { data: operations } = useOperationSummaries();

    return useMemo(() => {
        if (!operations || operations.length === 0) {
            return [];
        }

        const deviceOperationSet = new Set<string>();

        for (const operation of operations) {
            for (const deviceOperation of operation.device_operation_names) {
                deviceOperationSet.add(deviceOperation);
            }
        }

        return Array.from(deviceOperationSet);
    }, [operations]);
};

/**
 * @description returns start address of the first L1 small buffer. this is interim solution until BE can collect to devices table
 */
export const useGetL1SmallMarker = (): number => {
    const { data: buffers } = useGetAllBuffers(BufferType.L1_SMALL);
    const l1Size = useGetL1Size();
    return useMemo(() => {
        const addresses = buffers?.map((buffer) => {
            return buffer.address;
        }) || [l1Size ?? L1_DEFAULT_MEMORY_SIZE];

        let min = Infinity;
        for (let i = 0; i < addresses.length; i++) {
            if (addresses[i] < min) {
                min = addresses[i];
            }
        }
        return min === Infinity ? (l1Size ?? L1_DEFAULT_MEMORY_SIZE) : min;
    }, [buffers, l1Size]);
};

/**
 * @description returns start of a usable memory region for L1. This assumes identical device configuration.
 */
export const useGetL1StartMarker = (): number => {
    const { data: devices } = useDevices();

    return useMemo(() => {
        if (devices && devices.length > 0) {
            return devices[0].address_at_first_l1_cb_buffer;
        }
        return 0;
    }, [devices]);
};

export const useGetL1Size = (): number => {
    const { data: devices } = useDevices();

    return useMemo(() => {
        if (devices && devices.length > 0) {
            return devices[0].worker_l1_size;
        }
        return 0;
    }, [devices]);
};

/** The L1 bank count an interleaved buffer spreads over, if the devices record one. Assumes identical devices. */
export const useGetL1BankCount = (): number | null => {
    const { data: devices } = useDevices();

    return normaliseL1BankCount(devices?.[0]?.l1_num_banks);
};

export const fetchOperationBuffers = async (reportId: string | null, operationId: number) =>
    fetchMemoryReportData<BuffersByOperation>(`${Endpoints.OPERATION_BUFFERS}/${operationId}`, reportId);

export const useOperationBuffers = (operationId: number) => {
    // Scope the cache by the active report's path. Operation ids reset per
    // report, so a key of `[..., operationId]` collides across reports and
    // serves the previously-loaded report's payload when the same id is
    // revisited under the new one. See #1674.
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<BuffersByOperation, AxiosError>({
        queryKey: [OPERATION_BUFFERS_QUERY_KEY, operationId, activeProfilerReport?.path],
        queryFn: () => fetchOperationBuffers(getFolderReportId(activeProfilerReport), operationId),
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

// Not currently used
// const fetchReportMeta = async (): Promise<ReportMetaData> => {
//     const { data: meta } = await axiosInstance.get<ReportMetaData>(Endpoints.CONFIG);

//     return meta;
// };

const fetchDevices = async (reportId: string | null, report: ReportFolder | RemoteFolder) => {
    const meta = await fetchMemoryReportData<DeviceInfo[]>(Endpoints.DEVICES, reportId);

    if (meta.length === 0) {
        createToastNotification(
            'Data integrity warning: No device information provided.',
            getErroredReportFolderLabel(report),
            ToastType.WARNING,
        );
    }

    return [...new Map(meta.map((device) => [device.device_id, device])).values()];
};

export interface PerformanceReportResponse {
    report: PerfTableRow[];
    stacked_report: StackedPerfRow[];
    signposts?: Signpost[];
    // True when a signpost range was asked of a report holding no signposts: the
    // report is then whole rather than the window the range names.
    signpost_range_ignored?: boolean;
    // Any hardware counter column, which the rows' headline keys miss for a capture of other groups only.
    has_hardware_counters?: boolean;
    // The devices the CSV names; a merged row on a report of several is one device's.
    device_count?: number | null;
}

// Takes the params as one object rather than positionally: `hideHostOps`,
// `mergeDevices` and `tracingMode` are adjacent booleans, so a positional
// signature lets two of them be swapped without a type error while the query key
// is still built from the correct object — a request cached under a key that
// misdescribes it.
const fetchPerformanceReport = async (name: string | null, params: PerformanceReportParams) => {
    const { data } = await axiosInstance.get<PerformanceReportResponse>(Endpoints.PERFORMANCE_RESULTS_REPORT, {
        params: {
            name,
            group_by: params.groupBy,
            start_signpost: params.startSignpost?.op_code,
            end_signpost: params.endSignpost?.op_code,
            hide_host_ops: params.hideHostOps,
            merge_devices: params.mergeDevices,
            tracing_mode: params.tracingMode,
        },
    });

    return data;
};

const fetchNPEManifest = async (): Promise<NPEManifestEntry[]> => {
    const ajv = new Ajv();
    const validateNPEManifest = ajv.compile(npeManifestSchema);
    const { data } = await axiosInstance.get<NPEManifestEntry[]>(`${Endpoints.PERFORMANCE}/npe/manifest`);
    const valid = validateNPEManifest(data);
    if (!valid) {
        // eslint-disable-next-line no-console
        console.error('Invalid NPE manifest:', validateNPEManifest.errors);
        throw new Error(validateNPEManifest.errors?.map((err) => ` ${err.message}`).join(', '));
    }
    return data;
};

export const useGetNPEManifest = () => {
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);

    return useQuery<NPEManifestEntry[], AxiosError>({
        queryFn: () => fetchNPEManifest(),
        queryKey: [NPE_MANIFEST_QUERY_KEY, activePerformanceReport],
        retry: false,
    });
};

const NPE_TEXT_GET_OPTIONS = {
    responseType: 'text' as const,
    transitional: { forcedJSONParsing: false },
};

// Own AbortController (not React Query's signal): Strict Mode remount must not
// abort a multi-hundred-MB download. Report switch / overlapping fetch aborts the prior.
let activeNpeRequestAbort: AbortController | null = null;

/**
 * Exported for contract tests; prefer useNpe / useNPETimelineFile at call sites.
 *
 * Contract: at most one NPE download may be in flight application-wide. Every
 * caller shares `activeNpeRequestAbort`, so a second call aborts the first —
 * callers must be mutually exclusive (see isNpeQueryEnabled / isTimelineQueryEnabled
 * in NPE.tsx). A concurrent caller would kill a sibling's multi-hundred-MB download
 * and surface the CanceledError as INVALID_NPE_DATA, since it carries no HTTP status.
 */
export const fetchNpeText = async (url: string, config?: AxiosRequestConfig): Promise<NPEData> => {
    // Abort any prior NPE download before starting a new one (key change / refetch).
    // Do not wire React Query's AbortSignal — Strict Mode remount must join in-flight work.
    activeNpeRequestAbort?.abort();
    const abortController = new AbortController();
    activeNpeRequestAbort = abortController;
    try {
        const response = await axiosInstance.get<string>(url, {
            ...NPE_TEXT_GET_OPTIONS,
            ...config,
            signal: abortController.signal,
        });
        try {
            // Parse then drop the text body so RQ caches only the object graph.
            const parsed = parseNpeAxiosResponseData(response.data);
            (response as { data: string | null }).data = null;
            return convertLinkDemand(parsed);
        } catch (error) {
            // Drop the huge string before throwing so the synthetic error does not
            // keep it alive via the response reference.
            (response as { data: string | null }).data = null;
            // CONVENTIONS.md: client-side JSON failures → synthetic 422 AxiosError.
            const message = error instanceof Error ? error.message : 'Failed to parse NPE response';
            return throwNpeClientAxiosError(message, NpeClientErrorKind.PARSE, response);
        }
    } finally {
        if (activeNpeRequestAbort === abortController) {
            activeNpeRequestAbort = null;
        }
    }
};

const fetchNPETimeline = async (fileName: string): Promise<NPEData> => {
    return fetchNpeText(`${Endpoints.PERFORMANCE}/npe/timeline`, {
        params: { filename: fileName },
    });
};

export const useNPETimelineFile = (fileName: string | undefined) => {
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);
    const location = useAtomValue(performanceReportLocationAtom);

    return useQuery<NPEData, AxiosError>({
        queryFn: () => fetchNPETimeline(fileName!),
        // instanceId matches useNpeSummary/useNpeWindow — basename-only keys bleed
        // cached whole-file payloads across instances on a name collision. The server
        // reads the file from the active performance report's `npe_viz` folder, so the
        // report is in the key too: another report's trace of the same name is another file.
        queryKey: [NPE_TIMELINE_QUERY_KEY, getOrCreateInstanceId(), location, activePerformanceReport?.path, fileName],
        retry: false,
        enabled: !!fileName,
    });
};

interface MetaData {
    architecture: DeviceArchitecture | null;
    frequency: number | null;
    max_cores: number | null;
}

const fetchDeviceMeta = async (name: string | null) => {
    const { data } = await axiosInstance.get<MetaData>(`${Endpoints.PERFORMANCE}/device-log/meta`, {
        params: { name },
    });

    return data;
};

const fetchClusterDescription = async (reportId: string | null): Promise<ClusterModel> => {
    const data = await fetchMemoryReportData<ClusterModel>(Endpoints.CLUSTER_DESCRIPTOR, reportId);

    try {
        const meshData = await fetchMemoryReportData<MeshData>(Endpoints.MESH_DESCRIPTOR, reportId);

        if (meshData?.chips) {
            data.chips = meshData.chips;
        }
    } catch (err) {
        // Another report's mesh must not be mistaken for this one having none
        if (isReportChangedError(err)) {
            throw err;
        }

        // eslint-disable-next-line no-console
        console.error('mesh-descriptor not found', err);
    }

    return data;
};

export const useGetClusterDescription = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);

    return useQuery<ClusterModel | null, AxiosError>({
        queryFn: () => fetchClusterDescription(getFolderReportId(activeProfilerReport)),
        queryKey: [CLUSTER_DESCRIPTION_QUERY_KEY, activeProfilerReport?.path],
        ...getMemoryReportRetry(),
        // The descriptor lives beside the memory report, so without one the request can
        // only 404. The navigation reads this to decide whether Topology is reachable and
        // is mounted before any report is chosen.
        enabled: !!activeProfilerReport?.path,
        // Report-bound: the key carries the report path, so switching reports refetches and
        // nothing else can change the answer for a given one.
        staleTime: Infinity,
    });
};

// Guards against runaway probing if the backend stops signalling world end.
const MAX_PROBE_RANKS = 32;

const fetchClusterDescriptorForRank = async (reportId: string | null, rank: number): Promise<ClusterModel> =>
    fetchMemoryReportData<ClusterModel>(Endpoints.CLUSTER_DESCRIPTOR, reportId, {
        params: { rank },
    });

const fetchMeshDescriptorForRank = async (reportId: string | null, rank: number): Promise<MeshData | null> => {
    try {
        const data = await fetchMemoryReportData<MeshDescriptorResponse>(Endpoints.MESH_DESCRIPTOR, reportId, {
            params: { rank },
        });
        // Backend can return single-doc or `{ docs: [...] }` envelope.
        return pickMeshDocForRank(data, rank);
    } catch (err) {
        // Another report's mesh must not be mistaken for this one having none
        if (isReportChangedError(err)) {
            throw err;
        }

        // mesh-descriptor is optional in some reports
        // eslint-disable-next-line no-console
        console.warn(`mesh-descriptor for rank ${rank} not available`, err);
        return null;
    }
};

const fetchRankSlice = async (reportId: string | null, rank: number): Promise<PerRankInput> => {
    const [descriptor, mesh] = await Promise.all([
        fetchClusterDescriptorForRank(reportId, rank),
        fetchMeshDescriptorForRank(reportId, rank),
    ]);
    // Mesh-descriptor wins; `descriptor.chips` is the fallback for galaxy
    // reports that don't ship a separate mesh file.
    const meshChips = mesh?.chips ?? descriptor.chips ?? null;
    return { rank, descriptor, meshDescriptor: meshChips };
};

const fetchClusterTopology = async (reportId: string | null): Promise<ClusterTopology> => {
    // Rank 0 anchors detection (the backend serves either the legacy
    // single-host or the multi-host rank-tagged descriptor).
    const rank0Slice = await fetchRankSlice(reportId, 0);

    if (!looksLikeRankedDescriptor(rank0Slice.descriptor)) {
        return stitchClusterTopology([rank0Slice]);
    }

    // TODO(#1241): replace serial probing with a dedicated rank-metadata
    // endpoint so per-rank fetches can fan out in parallel.
    const perRankInputs: PerRankInput[] = [rank0Slice];
    for (let nextRank = 1; nextRank < MAX_PROBE_RANKS; nextRank += 1) {
        try {
            // eslint-disable-next-line no-await-in-loop
            const slice = await fetchRankSlice(reportId, nextRank);
            perRankInputs.push(slice);
        } catch (err) {
            // Backend signals world end via 400 rank_out_of_range or
            // 404 missing_rank_file. Anything else (5xx, network) should
            // surface so React Query can mark the topology errored rather
            // than silently truncating it.
            const status = err instanceof AxiosError ? err.response?.status : undefined;
            if (status === 400 || status === 404) {
                break;
            }
            throw err;
        }
    }

    return stitchClusterTopology(perRankInputs);
};

export const useGetClusterTopology = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);

    return useQuery<ClusterTopology | null, AxiosError>({
        queryFn: () => fetchClusterTopology(getFolderReportId(activeProfilerReport)),
        queryKey: [CLUSTER_TOPOLOGY_QUERY_KEY, activeProfilerReport?.path],
        initialData: null,
        ...getMemoryReportRetry(),
    });
};

export const useOperationsList = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<OperationDescription[], AxiosError>({
        queryFn: () =>
            activeProfilerReport !== null
                ? fetchOperations(getFolderReportId(activeProfilerReport))
                : Promise.resolve([]),
        queryKey: [OPERATIONS_QUERY_KEY, activeProfilerReport?.path],
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

/**
 * @description Every operation's tensors, arguments, duration, error and call site: the whole
 * operations list without captured graphs or stack trace text. Reach for `useOperationsList` only
 * where a view draws an operation's graph. #2460
 */
export const useOperationRecords = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<OperationRecord[], AxiosError>(operationRecordsQueryOptions(activeProfilerReport));
};

/**
 * Every operation's summary. The server sends them as one page until #1574, and this reads only
 * that page, so a paged answer is refused: read as the whole report, its first page would end the
 * range early, likely leave the reports unlinked, and still record the report as loaded.
 */
const fetchOperationSummaries = async (reportId: string | null): Promise<OperationSummary[]> => {
    return readSinglePage<OperationSummary>(
        Endpoints.OPERATION_SUMMARIES,
        await fetchMemoryReportData<OperationSummariesResponse>(Endpoints.OPERATION_SUMMARIES, reportId),
    );
};

/**
 * @description What the app shell reads of every operation: no captured graphs or stack trace
 * text, so a route that shows no per-op detail never downloads them. Reach for
 * `useOperationsList` only where a view renders more than these fields. #2460
 */
export const useOperationSummaries = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<OperationSummary[], AxiosError>({
        queryFn: () =>
            activeProfilerReport !== null
                ? fetchOperationSummaries(getFolderReportId(activeProfilerReport))
                : Promise.resolve([]),
        queryKey: [OPERATION_SUMMARIES_QUERY_KEY, activeProfilerReport?.path],
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

const fetchAllocationFailureDetails = async (reportId: string | null): Promise<AllocationFailureDetail[]> =>
    (await fetchMemoryReportData<AllocationFailureResponseEntry[]>(Endpoints.ALLOCATION_FAILURES, reportId)).map(
        toAllocationFailureDetail,
    );

/**
 * @description Every allocation failure in the active memory report, with the device operations
 * whose launch it stopped. The server parses them, so no captured graph is downloaded. #2460
 * @param enabled Whether to read them at all: the performance view shows them only on a linked
 * pair, and the operations list always.
 */
export const useAllocationFailureDetails = (enabled: boolean) => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<AllocationFailureDetail[], AxiosError>({
        queryFn: () => fetchAllocationFailureDetails(getFolderReportId(activeProfilerReport)),
        queryKey: [ALLOCATION_FAILURES_QUERY_KEY, activeProfilerReport?.path],
        enabled: enabled && activeProfilerReport !== null,
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

const fetchCircularBufferAllocations = async (
    reportId: string | null,
): Promise<CircularBufferAllocationResponseEntry[]> =>
    fetchMemoryReportData<CircularBufferAllocationResponseEntry[]>(Endpoints.CIRCULAR_BUFFER_ALLOCATIONS, reportId);

/**
 * @description Every circular buffer the allocation-size histogram counts in the active memory
 * report. The server reads them from the captured graphs, so none is downloaded. #2460
 */
export const useCircularBufferAllocations = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<CircularBufferAllocationResponseEntry[], AxiosError>({
        queryFn: () => fetchCircularBufferAllocations(getFolderReportId(activeProfilerReport)),
        queryKey: [CIRCULAR_BUFFER_ALLOCATIONS_QUERY_KEY, activeProfilerReport?.path],
        enabled: activeProfilerReport !== null,
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

const fetchDramFallbacks = async (reportId: string | null): Promise<Map<number, DramFallback>> => {
    const entries = await fetchMemoryReportData<DramFallbackResponseEntry[]>(Endpoints.DRAM_FALLBACKS, reportId);

    return new Map(entries.map((entry) => [entry.operation_id, toDramFallback(entry)]));
};

/**
 * @description Likely DRAM fallbacks in the active memory report, keyed by operation id. The
 * server infers them, so no operation's tensors or arguments are downloaded. #2460
 * @param enabled Whether to read them at all: the performance view shows them only on a linked pair.
 */
export const useDramFallbackMap = (enabled: boolean) => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<Map<number, DramFallback>, AxiosError>({
        queryFn: () => fetchDramFallbacks(getFolderReportId(activeProfilerReport)),
        queryKey: [DRAM_FALLBACKS_QUERY_KEY, activeProfilerReport?.path],
        enabled: enabled && activeProfilerReport !== null,
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

const fetchL1Peak = async (reportId: string | null): Promise<L1PeakResponse> =>
    toL1PeakResponse(await fetchMemoryReportData<L1PeakResponsePayload>(Endpoints.L1_PEAK, reportId));

/**
 * @description The active memory report's L1 peak, decomposed per operation. The server replays
 * the captured graphs, so none is downloaded. #2460
 */
export const useL1Peak = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<L1PeakResponse, AxiosError>({
        queryFn: () => fetchL1Peak(getFolderReportId(activeProfilerReport)),
        queryKey: [L1_PEAK_QUERY_KEY, activeProfilerReport?.path],
        enabled: activeProfilerReport !== null,
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

const fetchReportErrors = async (reportId: string | null): Promise<ReportError[]> =>
    fetchMemoryReportData<ReportError[]>(Endpoints.ERRORS, reportId);

export const useReportErrors = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<ReportError[], AxiosError>({
        queryFn: () => fetchReportErrors(getFolderReportId(activeProfilerReport)),
        queryKey: [REPORT_ERRORS_QUERY_KEY, activeProfilerReport?.path],
        enabled: activeProfilerReport !== null,
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

export const useOperationListRange = (): NumberRange | null => {
    const response = useOperationSummaries();

    return useMemo(
        () => (response?.data?.length ? [response.data?.[0].id, response.data?.[response.data.length - 1].id] : null),
        // TODO: this used to rely on response.isLoading... which iis an invalid dependency. will have to wait for david to come back.
        // this fixes https://github.com/tenstorrent/ttnn-visualizer/issues/613
        [response.data],
    );
};

const fetchNpeOpTrace = async () => fetchNpeText(Endpoints.NPE);

export const useNpe = (fileName: string | null) => {
    return useQuery<NPEData, AxiosError>({
        queryFn: () => fetchNpeOpTrace(),
        // instanceId matches useNpeSummary/useNpeWindow — basename-only keys bleed
        // cached whole-file payloads across instances on a name collision.
        queryKey: [NPE_QUERY_KEY, getOrCreateInstanceId(), fileName],
        retry: false,
        staleTime: 30000,
        enabled: fileName !== null,
    });
};

// Names the trace a windowed read is of. An uploaded trace is the instance's own;
// a performance report's is a file in that report's `npe_viz` folder, so the route
// is told its name and the report is in the key: another report's trace of the
// same name is another file (#2461).
interface NpeTraceQuery {
    summaryKey: readonly unknown[];
    windowKeyPrefix: readonly unknown[];
    params: { filename?: string };
}

const useNpeTraceQuery = (fileName: string | null, origin: NpeTraceOrigin): NpeTraceQuery => {
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);
    const location = useAtomValue(performanceReportLocationAtom);
    const instanceId = getOrCreateInstanceId();

    return useMemo(() => {
        if (origin === NpeTraceOrigin.PERFORMANCE_REPORT) {
            const trace = [instanceId, location, activePerformanceReport?.path, fileName];

            return {
                summaryKey: [NPE_PERFORMANCE_SUMMARY_QUERY_KEY, ...trace],
                windowKeyPrefix: [NPE_PERFORMANCE_WINDOW_QUERY_KEY, ...trace],
                params: fileName === null ? {} : { filename: fileName },
            };
        }

        // instanceId is part of the key because staleTime is Infinity — a bare basename
        // key would serve one instance's cached report to another on a name collision.
        return {
            summaryKey: [NPE_SUMMARY_QUERY_KEY, instanceId, fileName],
            windowKeyPrefix: [NPE_WINDOW_QUERY_KEY, instanceId, fileName],
            params: {},
        };
    }, [activePerformanceReport?.path, fileName, instanceId, location, origin]);
};

const fetchNpeSummary = async (params: NpeTraceQuery['params'], signal?: AbortSignal): Promise<NpeSummary> => {
    const response = await axiosInstance.get<NpeSummary>(Endpoints.NPE_SUMMARY, { params, signal });
    const { data } = response;
    const shapeError = validateNpeSummary(data);
    if (shapeError) {
        throwNpeClientAxiosError(shapeError, NpeClientErrorKind.SHAPE, response);
    }
    return data;
};

// #861 windowed loading: per-step aggregates for the whole trace, small enough
// to load once; transfers/link_demand come from useNpeWindow per visited step.
export const useNpeSummary = (fileName: string | null, origin: NpeTraceOrigin) => {
    const { summaryKey, params } = useNpeTraceQuery(fileName, origin);

    return useQuery<NpeSummary, AxiosError>({
        queryFn: ({ signal }) => fetchNpeSummary(params, signal),
        queryKey: summaryKey,
        retry: false,
        staleTime: Infinity,
        enabled: fileName !== null,
    });
};

const fetchNpeWindow = async (params: NpeTraceQuery['params'], t: number, signal?: AbortSignal): Promise<NpeWindow> => {
    const response = await axiosInstance.get<NpeWindow>(Endpoints.NPE_WINDOW, {
        params: { ...params, t },
        // React Query aborts this signal when the query is superseded; passing it
        // lets axios cancel abandoned seeks during play/scrub instead of letting a
        // storm of in-flight /npe/window requests all resolve and churn the cache.
        signal,
    });
    const { data } = response;
    const shapeError = validateNpeWindow(data);
    if (shapeError) {
        throwNpeClientAxiosError(shapeError, NpeClientErrorKind.SHAPE, response);
    }
    return data;
};

export const useNpeWindow = (fileName: string | null, origin: NpeTraceOrigin, t: number | null) => {
    const { windowKeyPrefix, params } = useNpeTraceQuery(fileName, origin);

    return useQuery<NpeWindow, AxiosError>({
        queryFn: ({ signal }) => fetchNpeWindow(params, t!, signal),
        queryKey: [...windowKeyPrefix, t],
        retry: false,
        staleTime: Infinity,
        // Keep the previous window visible while a seek's fetch is in flight so
        // the graph doesn't flash empty on every scrub.
        placeholderData: keepPreviousData,
        enabled: fileName !== null && t !== null,
    });
};

const fetchMlirJson = async (): Promise<GraphBundle> => {
    const { data } = await axiosInstance.get<GraphBundle>(Endpoints.MLIR);
    return data;
};

export const useMlir = (fileName: string | null) => {
    return useQuery<GraphBundle, AxiosError>({
        queryFn: () => fetchMlirJson(),
        queryKey: [MLIR_QUERY_KEY, fileName],
        retry: false,
        staleTime: Infinity,
        enabled: fileName !== null,
    });
};

/**
 * One operation's detail, its captured graph included: what Operation Details shows, and what the
 * GraphTree fetches for an operation it expands, so the two share one cache entry. #2460
 *
 * Scoped by the active report's path. Operation ids reset per report, so a key of
 * `[..., operationId]` collides across reports and serves the previously-loaded report's payload
 * when the same id is revisited under the new one. See #1674.
 */
export const operationDetailQueryOptions = (
    operationId: number | null,
    activeProfilerReport: Pick<ReportFolder, 'path' | 'syncedName'> | null,
) =>
    queryOptions<OperationDetailsData, AxiosError>({
        queryFn: () => fetchOperationDetails(getFolderReportId(activeProfilerReport), operationId),
        queryKey: [OPERATION_DETAIL_QUERY_KEY, operationId, activeProfilerReport?.path],
        ...getMemoryReportRetry(2, (retryAttempt) => Math.min(retryAttempt * 100, 500)),
        staleTime: Infinity,
    });

/**
 * @description One operation's whole detail from `GET /api/operations/<id>`, without the whole
 * operations list. A null id resolves to `defaultOperation` without a request. Shares its cache
 * with `useOperationDetails`, so the Operation Details route reuses what the tensor drawer read.
 */
export const useOperationDetailQuery = (operationId: number | null) => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);

    return useQuery(operationDetailQueryOptions(operationId, activeProfilerReport));
};

export const useOperationDetails = (operationId: number | null) => {
    const { data: operations } = useOperationRecords();

    const operation = useMemo(
        () => operations?.find((_operation) => _operation.id === operationId) || null,
        [operations, operationId],
    );

    const operationDetails = useOperationDetailQuery(operationId);

    const buffersSummary = useMemo(
        () => (operationDetails.data ? summariseOperationBuffers(operationDetails.data.buffers) : []),
        [operationDetails.data],
    );

    const augmentedOperationDetails = useMemo(() => {
        if (!operationDetails.data) {
            return operationDetails;
        }

        return {
            ...operationDetails,
            data: {
                ...operationDetails.data,
                buffersSummary,
            },
        };
    }, [operationDetails, buffersSummary]);

    return {
        operation,
        operationDetails: augmentedOperationDetails,
    };
};

export const usePreviousOperationDetails = (operationId: number) => {
    // TODO: change to return array and number of previous operations
    const { data: operations } = useOperationRecords();

    const operation = operations?.find((_operation, index, operationList) => {
        return operationList[index + 1]?.id === operationId;
    });

    return useOperationDetails(operation ? operation.id : null);
};

export const usePreviousOperation = (operationId: number) => {
    const { data: operations } = useOperationRecords();

    const operation = operations?.find((_operation, index, operationList) => {
        return operationList[index + 1]?.id === operationId;
    });

    return operation ? { id: operation.id, name: operation.name } : undefined;
};

export const useNextOperation = (operationId: number) => {
    const { data: operations } = useOperationRecords();

    const operation = operations?.find((_operation, index, operationList) => {
        return operationList[index - 1]?.id === operationId;
    });

    return operation ? { id: operation.id, name: operation.name } : undefined;
};

// Memoised across call sites, not per hook invocation:
// `useGetDeviceOperationListPerf` is read by several hooks and by one component
// instance per virtualised row, so `useMemo` would rebuild both order candidates
// and rerun the O(rows) match for each. The inputs are shared React Query results.
// Callers must not mutate the derived values — they share them now.
// The linkable device operations come from the operation summaries, which the server derives
// with the port of `getLinkableDeviceOperations`, so the link needs no captured graph (#2460).
// The agent tools build the same two orders in `device_operation_orders`
// (`backend/ttnn_visualizer/agent/linking.py`); mirror a change there.
const getDeviceOperationOrderCandidates = memoiseLatest(
    (summaries?: OperationSummary[]): DeviceOperationOrderCandidates => {
        const functionStartOperations: DeviceOperationMapping[] = [];
        const functionEndOperations: DeviceOperationMapping[] = [];

        if (!summaries) {
            return { functionStartOperations, functionEndOperations };
        }

        for (const summary of summaries) {
            const { starts, ends } = summary.linkable_device_operations;

            for (const { name, start_node_id: startNodeId } of starts) {
                functionStartOperations.push({
                    name,
                    id: summary.id,
                    operationName: summary.name,
                    startNodeId,
                });
            }

            for (const { name, start_node_id: startNodeId } of ends) {
                functionEndOperations.push({
                    name,
                    id: summary.id,
                    operationName: summary.name,
                    startNodeId,
                });
            }
        }

        return { functionStartOperations, functionEndOperations };
    },
);

const getDeviceOperationListPerf = memoiseLatest(matchDeviceOperationOrdersToPerf);

const getOpToPerfIds = memoiseLatest((matched: DeviceOperationMapping[]): OpPerfLink[] =>
    matched.map(({ id, perfData }) => ({ opId: id, perfId: perfData?.id })),
);

const getDeviceOperationListPerfByOpId = memoiseLatest((matched: DeviceOperationMapping[]) => {
    const mappingsByOpId = new Map<number, DeviceOperationMapping[]>();

    for (const mapping of matched) {
        const existing = mappingsByOpId.get(mapping.id);

        if (existing) {
            existing.push(mapping);
        } else {
            mappingsByOpId.set(mapping.id, [mapping]);
        }
    }

    return mappingsByOpId;
});

const REPORT_SIDES: Record<SettledReportKind, { keys: ReadonlySet<string>; role: ReportLinkRole }> = {
    [ReportKind.PROFILER]: { keys: MEMORY_REPORT_QUERY_KEYS, role: ReportLinkRole.PROFILER },
    [ReportKind.PERFORMANCE]: { keys: PERFORMANCE_REPORT_QUERY_KEYS, role: ReportLinkRole.PERFORMANCE },
};

/** @description Whether a query belongs to one side's report: its memory report, or its performance report. */
export const isReportSideQuery = (queryKey: QueryKey, kind: SettledReportKind): boolean => {
    const { keys, role } = REPORT_SIDES[kind];
    const [name, segment] = queryKey;

    if (name === REPORT_FINGERPRINTS_QUERY_KEY) {
        return segment === role;
    }

    return typeof name === 'string' && keys.has(name);
};

const reportSideFilter = (kind: SettledReportKind, keepComparisons = false): QueryFilters => ({
    predicate: ({ queryKey }) =>
        isReportSideQuery(queryKey, kind) &&
        !(keepComparisons && queryKey[0] === PERFORMANCE_COMPARISON_REPORT_QUERY_KEY),
});

/**
 * The derived caches are module-level, so dropping the queries alone would leave the old
 * report's rows reachable from them for the lifetime of the page. The memory side resets
 * all of them, since every one derives from its operations. The performance side keeps
 * the order candidates, which derive from the memory report's operations alone.
 */
const resetDerivedReportCaches = (kind: SettledReportKind) => {
    if (kind === ReportKind.PROFILER) {
        getDeviceOperationOrderCandidates.reset();
        getRunAllocations.reset();
    }

    getDeviceOperationListPerf.reset();
    getOpToPerfIds.reset();
    getDeviceOperationListPerfByOpId.reset();
    sumLinkedReportDeviceTimeUs.reset();
};

/**
 * @description Drops one side's cached report queries, memory or performance, along with
 * the values derived from them, and leaves the other side alone. Call it before the new
 * report is made active, and only once it will be: a failed upload changes nothing, so it
 * must not cost the active report its cache. One into the active report's own folder is
 * `refreshReportCaches` instead.
 *
 * `keepComparisons` keeps the comparison reports on a performance pick that leaves their
 * files as they were, a pick from the local list say. Their keys hold their own folder and
 * filters, so they cannot answer for the new report, and `gcTime` releases them if the new
 * report's directory does not list them.
 *
 * `removeQueries` alone would abort an in-flight fetch too, but silently: a mounted reader
 * of it would stay fetching. `cancelQueries` reverts its state first, which wakes the reader.
 *
 * Synchronous on purpose. `cancelQueries` cancels each match before it returns, and
 * `removeQueries` is synchronous, so the drop is complete before the caller activates the
 * new report. That matters when the same path is activated again, a re-synced remote
 * folder say, whose keys equal the old ones.
 */
export const dropReportCaches = (
    queryClient: QueryClient,
    kind: SettledReportKind,
    { keepComparisons = false }: { keepComparisons?: boolean } = {},
) => {
    const filter = reportSideFilter(kind, keepComparisons);

    void queryClient.cancelQueries(filter);
    queryClient.removeQueries(filter);
    resetDerivedReportCaches(kind);

    if (kind === ReportKind.PERFORMANCE) {
        // A remote pick or an upload changes the connection the memory report's Source buttons used.
        void resetSourceFileAvailability(queryClient);
    }
};

/**
 * @description Asks again for one side's cached report queries where the report stays
 * active: a failed upload into its own folder, which may have replaced some of its files
 * before it was refused. No atom changes then, so no key does, and a removed query would
 * leave its mounted readers on the rows they hold. A reset tells them, and refetches the
 * mounted ones. The comparisons are left to `refreshLocalComparisonReport`, which resets
 * only one the upload can have touched.
 */
export const refreshReportCaches = (queryClient: QueryClient, kind: SettledReportKind) => {
    resetDerivedReportCaches(kind);
    void queryClient.resetQueries(reportSideFilter(kind, true));
};

/**
 * @description Asks again for a local comparison report and its device metadata after a failed
 * upload under its name, which may have replaced some of its files. Locally an upload lands
 * under its folder name, so only the local entries of that name can be stale: the active
 * report and remote namesakes are left as they are.
 */
export const refreshLocalComparisonReport = (queryClient: QueryClient, name: string) => {
    void queryClient.resetQueries({
        predicate: ({ queryKey: [key, , location, directory, keyName] }) =>
            (key === PERFORMANCE_COMPARISON_REPORT_QUERY_KEY ||
                (key === DEVICE_META_QUERY_KEY && directory !== null)) &&
            location === ReportLocation.LOCAL &&
            keyName === name,
    });
};

/**
 * Forgets what is cached of one memory report's operations, their summaries, metadata and source files, so the
 * next read of each asks the server again. All are keyed by folder path alone and never go
 * stale, so a report chosen again would otherwise be answered from an earlier attempt: an error
 * the server has since recovered from, or another location's report with the same folder name,
 * whose source file ids would open another file's contents.
 * Which files its Source buttons found goes too, as a file may have been restored since.
 *
 * Deliberately narrower than `MEMORY_REPORT_QUERY_KEYS`: these are the reads a load's outcome
 * is judged by, reset for one path. Dropping a whole side is `dropReportCaches`.
 */
export const resetMemoryReportReads = (queryClient: QueryClient, path: string) =>
    Promise.all([
        ...[
            OPERATIONS_QUERY_KEY,
            OPERATION_SUMMARIES_QUERY_KEY,
            OPERATION_RECORDS_QUERY_KEY,
            REPORT_METADATA_QUERY_KEY,
            REPORT_SOURCE_FILES_QUERY_KEY,
        ].map((key) => queryClient.resetQueries({ queryKey: [key, path], exact: true })),
        queryClient.resetQueries({ queryKey: getSourceFileAvailabilityReportKey(path) }),
    ]);

export const useGetDeviceOperationListPerf = () => {
    const { data: summaries } = useOperationSummaries();
    const deviceOperationOrderCandidates = getDeviceOperationOrderCandidates(summaries);
    const { data: devices } = useDevices();
    const { data } = useLinkedPerformanceReport();

    return getDeviceOperationListPerf(
        deviceOperationOrderCandidates,
        (data ?? EMPTY_PERF_RETURN).report,
        devices?.length ?? 0,
    );
};

/**
 * @description The matched device operations grouped by profiler op id, for
 * consumers that look up one operation at a time. Rendered once per row of a
 * virtualised list, a linear scan per lookup is O(rows) per row.
 */
export const useGetDeviceOperationListPerfByOpId = (): Map<number, DeviceOperationMapping[]> =>
    getDeviceOperationListPerfByOpId(useGetDeviceOperationListPerf());

/**
 * @description One entry per matched device operation, pairing its op id with
 * the perf row it matched. An operation that matched no perf row still gets an
 * entry, with `perfId` left `undefined` — consumers filter or coerce it
 * themselves (`mapOperationRangeToPerf` leans on `Number(undefined)` being
 * falsy, and `indexOpPerfLinks` leaves such entries out of its perf index).
 *
 * The perf ids come from the link-pinned report (`useLinkedPerformanceReport`),
 * not from the rows the performance tab is displaying. A row id survives host-op
 * and signpost filtering, so consumers can still join against those views. Only
 * merged rows' ids appear: with `mergeDevices: false` an operation's per-device
 * rows each carry their own id, and only the one the merge kept is here. Join
 * the performance table through `useOpToPerfIdForPerfTable`, which carries the
 * op onto the rest.
 */
export const useOpToPerfIdFiltered = () => getOpToPerfIds(useGetDeviceOperationListPerf());

export const usePerformanceRange = (): NumberRange | null => {
    const activeReportFolderName = useAtomValue(activePerformanceReportFolderNameAtom);
    const { data: perfData } = usePerformanceReport(activeReportFolderName);

    return useMemo(() => getPerformanceIdRange(perfData?.report), [perfData]);
};

interface ReportMetadata {
    version: SemVer;
    timestamp: string;
    duration: number;
    gitUrl: string | null;
    gitSha: string | null;
    worldSize: number;
}

export const fetchReportMetadata = async (reportId: string | null): Promise<ReportMetadata> => {
    const data = await fetchMemoryReportData<ReportMetadataResponse>(Endpoints.REPORT_METADATA, reportId);
    const parsedSchemaVersion = semverParse(data?.schema_version);
    const parsedDuration = Number(data?.total_duration_ns);
    // Single-host reports omit `world_size`; an absent or unparseable value is one rank.
    const parsedWorldSize = Number(data?.world_size);

    return {
        timestamp: data?.capture_timestamp_ns,
        duration: Number.isFinite(parsedDuration) ? parsedDuration : 0,
        version: parsedSchemaVersion,
        gitUrl: data?.git_url ?? null,
        gitSha: data?.git_sha ?? null,
        worldSize:
            Number.isFinite(parsedWorldSize) && parsedWorldSize >= SINGLE_HOST_WORLD_SIZE
                ? parsedWorldSize
                : SINGLE_HOST_WORLD_SIZE,
    } as ReportMetadata;
};

// The endpoint returns 422 on legacy reports that lack the table
export const useReportMetadata = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);

    return useQuery<ReportMetadata, AxiosError>({
        queryKey: [REPORT_METADATA_QUERY_KEY, activeProfilerReport?.path],
        queryFn: () => fetchReportMetadata(getFolderReportId(activeProfilerReport)),
        enabled: activeProfilerReport !== null,
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

/** Each path's id, leaving out a path paired with two ids; `paths` holds every path seen. */
const uniqueIdsByPath = (pairs: [string, number][]) => {
    const ids = new Map<string, number>();
    const shared = new Set<string>();
    pairs.forEach(([path, id]) => {
        const known = ids.get(path);
        if (known === undefined && !shared.has(path)) {
            ids.set(path, id);
        } else if (known !== undefined && known !== id) {
            ids.delete(path);
            shared.add(path);
        }
    });
    return { ids, paths: new Set(pairs.map(([path]) => path)) };
};

export const fetchReportSourceFiles = async (reportId: string | null): Promise<ReportSourceFiles> => {
    const data = await fetchMemoryReportData<SourceFileResponse[]>(Endpoints.SOURCE_FILES, reportId);

    // A stored path names its own file, so an alias equal to one, which the server already leaves
    // out, never takes it. A path two ids share otherwise is left out: validation trims stored
    // paths, so two rows can read alike, and a frame then reads by its exact path rather than a
    // guessed id.
    const storedIdsByPath = uniqueIdsByPath(data.map(({ id, path }) => [path, id]));
    const aliasIdsByPath = uniqueIdsByPath(
        data.flatMap(({ id, aliases }) => (aliases ?? []).map((alias): [string, number] => [alias, id])),
    );
    const idsByPath = new Map(storedIdsByPath.ids);
    aliasIdsByPath.ids.forEach((id, alias) => {
        if (!storedIdsByPath.paths.has(alias)) {
            idsByPath.set(alias, id);
        }
    });

    return {
        ids: new Set<number>(data.map(({ id }) => id)),
        idsByPath,
        storedPaths: storedIdsByPath.paths,
    };
};

/**
 * The source files the memory report holds. Stack trace frames link only to these, which
 * the viewer can read in either mode without probing each frame.
 */
export const useReportSourceFiles = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);

    return useQuery<ReportSourceFiles, AxiosError>({
        queryKey: [REPORT_SOURCE_FILES_QUERY_KEY, activeProfilerReport?.path],
        queryFn: () => fetchReportSourceFiles(getFolderReportId(activeProfilerReport)),
        enabled: activeProfilerReport !== null,
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

/**
 * The run one side's active folder holds. The instance answers for whichever reports
 * are active when it handles the request, which can already be a later pick, so an
 * answer about another folder is thrown away rather than cached under this one.
 */
const fetchActiveReportRun = async (role: ReportLinkRole, reportId: string | null): Promise<string | null> => {
    const { data } = await axiosInstance.get<ActiveReportRuns>(Endpoints.REPORT_FINGERPRINTS);
    const { folder, run } = data[role];

    if (getReportId(folder) !== reportId) {
        throw new Error(`Active ${role} report changed while its run was read`);
    }

    return run;
};

/**
 * One side's run, keyed like that side's report data: by its own path alone. A key
 * spanning both paths would refetch the unchanged side whenever the other is picked,
 * and a pick drops only its own side's entries, so the unchanged side's verdict data
 * would stay on the old run while this moved to the newer one.
 */
const useActiveReportFingerprint = (role: ReportLinkRole, report: ReportFolder | null) => {
    const reportId = getFolderReportId(report);

    return useQuery<string | null, AxiosError>({
        queryKey: [REPORT_FINGERPRINTS_QUERY_KEY, role, report?.path, reportId],
        queryFn: () => fetchActiveReportRun(role, reportId),
        enabled: report !== null,
        retry: false,
        staleTime: Infinity,
    });
};

/**
 * Which runs the active reports hold, so a recorded link names the run it was compared
 * against (#2069). `isPending` covers only the sides with an active report.
 */
export const useActiveReportFingerprints = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);
    const profiler = useActiveReportFingerprint(ReportLinkRole.PROFILER, activeProfilerReport);
    const performance = useActiveReportFingerprint(ReportLinkRole.PERFORMANCE, activePerformanceReport);

    const profilerRun = profiler.data ?? null;
    const performanceRun = performance.data ?? null;
    const data = useMemo<ActiveReportFingerprints>(
        () => ({ profiler: profilerRun, performance: performanceRun }),
        [profilerRun, performanceRun],
    );

    return {
        data,
        isPending:
            (activeProfilerReport !== null && profiler.isPending) ||
            (activePerformanceReport !== null && performance.isPending),
    };
};

export const useBufferChunks = (operationId: number, address?: number | string, bufferType?: BufferType) => {
    // Scope the cache by the active report's path. Operation ids reset per
    // report, so a key of `[..., operationId, ...]` collides across reports
    // and serves the previously-loaded report's payload when the same id is
    // revisited under the new one. See #1674.
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    return useQuery<BufferChunk[], AxiosError>({
        queryKey: [BUFFER_CHUNKS_QUERY_KEY, operationId, address, bufferType, activeProfilerReport?.path],
        queryFn: () => fetchBufferChunks(getFolderReportId(activeProfilerReport), operationId, address, bufferType),
        ...getMemoryReportRetry(3),
        staleTime: Infinity,
    });
};

/**
 * The report's tensors, each with a producer labelled by that operation's id, name and call site.
 * The records are read only when some tensor has a producer, through `loadOperationRecords`, so an
 * L1_Small-only read, whose tensors usually have none (#1291), reads no operations at all.
 */
export const fetchTensors = async (
    reportId: string | null,
    loadOperationRecords: () => Promise<OperationRecord[]>,
    bufferType?: BufferType,
): Promise<Tensor[]> => {
    const tensorList = await fetchMemoryReportData<Tensor[]>(Endpoints.TENSOR_LIST, reportId, {
        maxRedirects: 1,
        params: bufferType !== undefined ? { buffer_type: bufferType } : undefined,
    });

    if (!tensorList.some((t) => t.producers.length > 0)) {
        return tensorList;
    }

    // The first operation with each id, as a `find` over the list would pick: a capture that runs
    // into the next file's id range can repeat an id.
    const operationById = new Map<number, OperationRecord>();

    for (const operation of await loadOperationRecords()) {
        if (!operationById.has(operation.id)) {
            operationById.set(operation.id, operation);
        }
    }

    for (const tensor of tensorList) {
        if (tensor.producers.length > 0) {
            const outputTensor = operationById
                .get(tensor.producers[0])
                ?.outputs.find((output) => output.id === tensor.id);

            if (outputTensor) {
                tensor.operationIdentifier = outputTensor.operationIdentifier;
            }
        }
    }

    return tensorList;
};

export const useTensors = (bufferType?: BufferType) => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const queryClient = useQueryClient();

    return useQuery<Tensor[], AxiosError>({
        // Through the query cache, so a route that also reads the records makes one request.
        queryFn: () =>
            fetchTensors(
                getFolderReportId(activeProfilerReport),
                () => queryClient.fetchQuery(operationRecordsQueryOptions(activeProfilerReport)),
                bufferType,
            ),
        queryKey: [TENSORS_QUERY_KEY, activeProfilerReport?.path, bufferType ?? 'all'],
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

export const useDevices = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);

    return useQuery<DeviceInfo[], AxiosError>({
        queryFn: () =>
            activeProfilerReport !== null
                ? fetchDevices(getFolderReportId(activeProfilerReport), activeProfilerReport)
                : Promise.resolve([]),
        queryKey: [DEVICES_QUERY_KEY, activeProfilerReport?.path],
        ...getMemoryReportRetry(),
        staleTime: Infinity,
    });
};

export const fetchNextUseOfBuffer = async (address: number | null, consumers: number[]): Promise<BufferData> => {
    if (!address || !consumers.length) {
        return defaultBuffer;
    }

    const { data: buffer } = await axiosInstance.get(
        `${Endpoints.BUFFER}?address=${address}&operation_id=${consumers[consumers.length - 1]}`,
    );

    buffer.next_usage = buffer.operation_id - consumers[consumers.length - 1];

    return buffer;
};

export const useNextBuffer = (address: number | null, consumers: number[], queryKey: string) => {
    return useQuery<BufferData, AxiosError>({
        queryKey: [queryKey],
        queryFn: () => fetchNextUseOfBuffer(address, consumers),
        retry: false,
        staleTime: Infinity,
    });
};

export const useBuffers = (bufferType: BufferType | null, useRange?: boolean) => {
    const range = useAtomValue(selectedOperationRangeAtom);
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);

    const response = useQuery<BuffersByOperation[], AxiosError>({
        queryKey: [BUFFERS_BY_OPERATION_QUERY_KEY, bufferType, activeProfilerReport?.path],
        enabled: activeProfilerReport !== null,
        ...getMemoryReportRetry(),
        staleTime: Infinity,
        queryFn: async () => {
            if (activeProfilerReport === null) {
                await Promise.resolve([]);
            }
            const data = await fetchBuffersByOperation(getFolderReportId(activeProfilerReport), bufferType);
            // @ts-expect-error will happen with extra large data sets where we get a string instead of an array
            if (data === '' || !Array.isArray(data)) {
                throw new AxiosError(
                    `Invalid response: data is invalid or too large to render."`,
                    'ERR_INVALID_RESPONSE',
                );
            }

            return data;
        },
    });

    return useMemo(() => {
        if (response.data && range && useRange) {
            const filteredData = filterByOperationRange(response.data, range);

            return {
                ...response,
                data: filteredData,
            };
        }

        return response;
    }, [range, response, useRange]);
};

export const useL1PressureByOperation = (): L1PressureResult => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const { data: buffersByOperation, isLoading, isError } = useBuffers(BufferType.L1, false);
    // Each device's own L1 window comes from `devices`; the markers bound pressure only when no
    // device records L1 geometry. Both queries are awaited so we don't compute against a default
    // window before the real one resolves (which would briefly show one set of percentages and
    // then flicker into another).
    const { data: devices } = useDevices();
    const { data: l1SmallBuffers } = useGetAllBuffers(BufferType.L1_SMALL);
    const l1Start = useGetL1StartMarker();
    const l1End = useGetL1SmallMarker();

    return useMemo(
        () =>
            buildL1PressureResult({
                hasProfilerReport: activeProfilerReport !== null,
                isError,
                isLoading,
                buffersByOperation,
                devices,
                l1SmallBuffers,
                l1Start,
                l1End,
            }),
        [activeProfilerReport, buffersByOperation, devices, l1SmallBuffers, isError, isLoading, l1End, l1Start],
    );
};

/**
 * @description One report's device metadata: the active report's without a name, or the
 * named report's. The key names the report either way, so an unnamed read is not served
 * the previous active report's after a switch, and a comparison carries the folder it was
 * picked from, as `usePerfMetas` does, so a namesake in another folder is asked for afresh.
 */
export const usePerfMeta = (name?: string | null) => {
    const requestedName = name || null;
    const activeName = useAtomValue(activePerformanceReportFolderNameAtom);
    const location = useAtomValue(performanceReportLocationAtom);
    const comparisonDirectory = useAtomValue(comparisonPerformanceReportDirectoryAtom);
    const isActiveReport = requestedName === null || requestedName === activeName;

    return useQuery<MetaData, AxiosError>({
        queryFn: () => fetchDeviceMeta(requestedName),
        queryKey: getDeviceMetaQueryKey({
            name: requestedName ?? activeName,
            instanceId: getOrCreateInstanceId(),
            location,
            directory: isActiveReport ? null : comparisonDirectory,
        }),
        staleTime: Infinity,
    });
};

const EMPTY_REPORT_NAMES: string[] = [];
const EMPTY_DEVICE_METAS: (MetaData | null)[] = [];

// Module scope for a stable identity: the observer combines again whenever `combine` changes.
const combineDeviceMetas = (results: UseQueryResult<MetaData, AxiosError>[]): (MetaData | null)[] =>
    results.length === 0 ? EMPTY_DEVICE_METAS : results.map((result) => result.data ?? null);

/** Device meta for each comparison report, keyed in the same order as `reportNames`. */
export const usePerfMetas = (reportNames: string[] | null | undefined): (MetaData | null)[] => {
    // Stable empty list when unset so `queries` / `combine` keep referential equality across renders.
    const names = reportNames ?? EMPTY_REPORT_NAMES;
    const location = useAtomValue(performanceReportLocationAtom);
    const directory = useAtomValue(comparisonPerformanceReportDirectoryAtom);
    const queries = useMemo(
        () =>
            names.map(
                (name): UseQueryOptions<MetaData, AxiosError> => ({
                    queryKey: getDeviceMetaQueryKey({ name, instanceId: getOrCreateInstanceId(), location, directory }),
                    queryFn: () => fetchDeviceMeta(name),
                    staleTime: Infinity,
                }),
            ),
        [names, location, directory],
    );

    return useQueries({ queries, combine: combineDeviceMetas });
};

const useViewPerformanceReportParams = (): PerformanceReportParams => {
    const [startSignpost, endSignpost] = useAtomValue(filterBySignpostAtom);
    const hideHostOps = useAtomValue(hideHostOpsAtom);
    const mergeDevices = useAtomValue(mergeDevicesAtom);
    const tracingMode = useAtomValue(tracingModeAtom);
    const groupBy = useAtomValue(stackedGroupByAtom);

    return useMemo(
        () => ({
            startSignpost: startSignpost ?? null,
            endSignpost: endSignpost ?? null,
            hideHostOps,
            mergeDevices,
            tracingMode,
            groupBy: toBackendStackedGroupBy(groupBy),
        }),
        [startSignpost, endSignpost, hideHostOps, mergeDevices, tracingMode, groupBy],
    );
};

// Every filter is pinned, so this is a constant rather than a hook. Held at module
// scope for a stable identity; the query key is hashed structurally, so this is for
// readers rather than for React Query.
const LINKED_PERFORMANCE_REPORT_PARAMS: PerformanceReportParams = Object.freeze(getLinkedPerformanceReportParams());

const usePerformanceReportQuery = (name: string | null, params: PerformanceReportParams) => {
    const location = useAtomValue(performanceReportLocationAtom);

    const response = useQuery<PerformanceReportResponse, AxiosError>({
        queryFn: () => (name !== null ? fetchPerformanceReport(name, params) : Promise.resolve(EMPTY_PERF_RETURN)),
        queryKey: getPerformanceReportQueryKey({ name, instanceId: getOrCreateInstanceId(), location, params }),
        enabled: name !== null,
        retry: false,
        staleTime: Infinity,
    });

    return response;
};

const fetchOperationHardwareCounters = async (name: string | null, perfId: number) => {
    const { data } = await axiosInstance.get<OperationHardwareCounters>(`${Endpoints.PERFORMANCE_COUNTERS}/${perfId}`, {
        params: { name },
    });

    return data;
};

/** @description One row of the active performance report's hardware counters, every label. */
export const useOperationHardwareCounters = (perfId: number | null) => {
    const name = useAtomValue(activePerformanceReportFolderNameAtom);
    const location = useAtomValue(performanceReportLocationAtom);

    return useQuery<OperationHardwareCounters, AxiosError>({
        queryFn: () => fetchOperationHardwareCounters(name, perfId!),
        queryKey: getPerformanceCountersQueryKey({ name, instanceId: getOrCreateInstanceId(), location, perfId }),
        enabled: name !== null && perfId !== null,
        retry: false,
        staleTime: Infinity,
    });
};

/**
 * @description The performance report as the performance tab is currently
 * displaying it — every view filter applied.
 */
export const usePerformanceReport = (name: string | null) => {
    const params = useViewPerformanceReportParams();

    return usePerformanceReportQuery(name, params);
};

/**
 * @description The active performance report in the one shape the memory
 * report can be matched against: devices merged, host ops hidden, whole run.
 * Whether two reports come from the same run is a property of the reports, so
 * it must not move when the user changes how they are viewing the performance
 * tab (#1812).
 *
 * No performance-tab control moves this, tracing mode included — see
 * `LINKED_PERFORMANCE_REPORT_FILTERS` for why that toggle cannot change the row
 * order the match runs against once devices are merged.
 */
export const useLinkedPerformanceReport = () => {
    const name = useAtomValue(activePerformanceReportFolderNameAtom);

    return usePerformanceReportQuery(name, LINKED_PERFORMANCE_REPORT_PARAMS);
};

/**
 * @description `useOpToPerfIdFiltered` extended onto unmerged rows, for joining
 * the performance table. With devices unmerged, every per-device row of a linked
 * operation gets an entry, not only the one the merge kept (#2084). With devices
 * merged this is `useOpToPerfIdFiltered` unchanged.
 *
 * The per-device rows come from the linked report's `device_row_ids`, so this
 * requests nothing of its own: the linked report is already resident whenever an
 * operation is linked (#2177).
 */
export const useOpToPerfIdForPerfTable = () => {
    const mergeDevices = useAtomValue(mergeDevicesAtom);
    const opIdsMap = useOpToPerfIdFiltered();
    const { data: linked } = useLinkedPerformanceReport();
    const linkedRows = mergeDevices ? null : linked?.report;

    return useMemo(() => {
        if (!linkedRows?.length || opIdsMap.length === 0) {
            return opIdsMap;
        }

        const opIdByDeviceRowId = getDeviceRowOpIds(linkedRows, getOpIdByPerfId(opIdsMap));

        if (opIdByDeviceRowId.size === 0) {
            return opIdsMap;
        }

        return [...opIdsMap, ...[...opIdByDeviceRowId].map(([perfId, opId]) => ({ opId, perfId }))];
    }, [opIdsMap, linkedRows]);
};

interface ComparisonReportResult {
    report: PerformanceReportResponse | null;
    error: AxiosError | null;
}

// A client error is the report's own answer, a signpost range it does not hold say, and asking
// again gets the same one. Anything else, a dropped connection or a server error, may not.
const isComparisonRefusal = (error: unknown) => {
    const status = axios.isAxiosError(error) ? error.response?.status : undefined;

    return status !== undefined && status >= 400 && status < 500;
};

/**
 * One comparison report, with a refusal settled rather than thrown: it comes back as the
 * result's `error`. Thrown, it would be retried, and asked for again on every mount, where
 * an answer held under `staleTime: Infinity` is not. Any other failure is thrown, named, so
 * it is retried and asked for again when the comparisons mount next, rather than held as
 * the report's answer.
 */
const fetchComparisonReport = async (
    name: string,
    params: PerformanceReportParams,
): Promise<ComparisonReportResult> => {
    try {
        return { report: await fetchPerformanceReport(name, params), error: null };
    } catch (error) {
        const namedError = comparisonReportAxiosError(name, error);

        if (!isComparisonRefusal(error)) {
            throw namedError;
        }

        return { report: null, error: namedError };
    }
};

/**
 * The comparison reports as one result. A class rather than a plain object on purpose:
 * `useQueries` passes a `combine` result through `replaceEqualDeep`, which walks plain
 * objects and arrays. Plain, a slot that moved from one loaded report to another (a
 * comparison removed from the front, a filter toggled back) would be compared row by row
 * against the old report, copied, and left holding the old report's matching rows. An
 * instance is returned as it is, so each slot stays the cached report itself.
 */
class ComparisonReports {
    /** Lined up with the comparison list: `null` where a report could not be read or is still loading. */
    readonly data: (PerformanceReportResponse | null)[] | undefined;

    /** One per report that could not be read, naming it. */
    readonly failures: AxiosError[];

    /**
     * No comparison has anything to show yet, while one is still being read. One being
     * added while others are loaded is not loading, and nor is a set that was all refused.
     */
    readonly isLoading: boolean;

    /** Some comparison is being asked for. */
    readonly isFetching: boolean;

    /** Lined up with the comparison list: whether each report is still being read for the first time. */
    readonly pending: boolean[];

    constructor(
        data: (PerformanceReportResponse | null)[] | undefined,
        failures: AxiosError[],
        isLoading: boolean,
        isFetching: boolean,
        pending: boolean[],
    ) {
        this.data = data;
        this.failures = failures;
        this.isLoading = isLoading;
        this.isFetching = isFetching;
        this.pending = pending;
    }
}

const NO_COMPARISON_FAILURES: AxiosError[] = [];

const NO_COMPARISON_REPORTS = new ComparisonReports(undefined, NO_COMPARISON_FAILURES, false, false, []);

// Module scope for a stable identity: the observer combines again whenever `combine`
// changes, so an inline one would rebuild the result on every render.
// A refusal arrives as the result's `error`; any other failure as the query's, already named.
const combineComparisonReports = (results: UseQueryResult<ComparisonReportResult, AxiosError>[]): ComparisonReports => {
    if (results.length === 0) {
        return NO_COMPARISON_REPORTS;
    }

    const failures = results.flatMap((result) => {
        const failure = result.data?.error ?? (result.data?.report ? null : result.error);

        return failure ? [failure] : [];
    });

    return new ComparisonReports(
        results.map((result) => result.data?.report ?? null),
        failures.length > 0 ? failures : NO_COMPARISON_FAILURES,
        // A refusal settles as a success with no report, so it is not loading, yet has nothing to show either
        results.some((result) => result.isLoading) && !results.some((result) => result.data?.report),
        results.some((result) => result.isFetching),
        results.map((result) => result.isLoading),
    );
};

/**
 * @description The comparison reports, read with the performance tab's view filters.
 * `data` lines up with the comparison report list, with `null` where a report could
 * not be read or is still loading; `failures` names each that could not be read. The
 * likeliest is a signpost range a comparison report does not hold, since comparisons
 * are read with the active report's range -- and it costs only that report, not the
 * others.
 *
 * One query per report, so adding a comparison fetches only that report (#2458). The
 * ones already loaded stay on screen while it does: `isLoading` holds only while no
 * comparison has anything to show, and the added one's slot is empty, and `pending`, until it arrives.
 */
export const usePerformanceComparisonReport = (): ComparisonReports => {
    const reportNames = useAtomValue(comparisonPerformanceReportListAtom) ?? EMPTY_REPORT_NAMES;
    const directory = useAtomValue(comparisonPerformanceReportDirectoryAtom);
    const location = useAtomValue(performanceReportLocationAtom);
    const params = useViewPerformanceReportParams();

    const queries = useMemo(
        () =>
            reportNames.map(
                (name): UseQueryOptions<ComparisonReportResult, AxiosError> => ({
                    queryKey: getPerformanceComparisonReportQueryKey({
                        name,
                        instanceId: getOrCreateInstanceId(),
                        location,
                        directory,
                        params,
                    }),
                    queryFn: () => fetchComparisonReport(name, params),
                    staleTime: Infinity,
                }),
            ),
        [reportNames, location, directory, params],
    );

    return useQueries({ queries, combine: combineComparisonReports });
};

export const useInstance = () => {
    const activeProfilerReport = useAtomValue(activeProfilerReportAtom);
    const activePerformanceReport = useAtomValue(activePerformanceReportAtom);
    const activeNpe = useAtomValue(activeNpeOpTraceAtom);
    const activeMlirJson = useAtomValue(activeMlirJsonAtom);

    return useQuery<Instance | null, AxiosError>({
        queryFn: () => fetchInstance(),
        queryKey: [
            'fetch-instance',
            activeProfilerReport?.path,
            activePerformanceReport?.path,
            activeNpe,
            activeMlirJson,
        ],
    });
};

export interface ResolvedArchitecture {
    design: ChipDesign | null;
    /** The extent to draw: the design's, else the report's own grid when it states a drawable one. */
    grid: ChipDesign['grid'] | null;
    /** Populated only when a report supplied a descriptor that failed validation. */
    overrideProblems: string[] | null;
    /** Populated when the baked descriptors were withheld because the report's grid is none of theirs. */
    gridMismatch: { bakedGrids: ChipDesign['grid'][]; reported: ChipDesign['grid'] } | null;
}

/**
 * Resolve the chip design for `arch`, preferring a report-supplied descriptor.
 *
 * A valid override wins outright, so an arch with no baked entry renders its real
 * topology instead of toasting "Unsupported". A malformed one does *not* silently
 * fall back: it is reported, because a descriptor that was offered and rejected is
 * a different problem from one that was never there. See #1776.
 *
 * `reportedGrid` is the grid the report says it was captured on. It picks among the
 * baked descriptors for the arch, which are withheld when none is on that grid, since
 * one arch name can cover several grids (#1847, #2237).
 */
export const useArchitecture = (
    arch: DeviceArchitecture,
    socDescriptor?: unknown,
    reportedGrid?: Partial<ChipDesign['grid']>,
): ResolvedArchitecture => {
    const override = useMemo(() => parseSocDescriptorOverride(socDescriptor, arch), [socDescriptor, arch]);
    const reportedXSize = reportedGrid?.x_size;
    const reportedYSize = reportedGrid?.y_size;
    const reported = useMemo(() => parseReportedGrid(reportedXSize, reportedYSize), [reportedXSize, reportedYSize]);
    // Normalised, so `QUASAR` or `Wormhole_B0` from a producer still finds its descriptor.
    const bakedArch = stringToArchitecture(arch);
    const bakedDesigns = getBakedChipDesigns(bakedArch);
    const baked = reported ? findBakedChipDesign(bakedArch, reported) : getChipDesign(bakedArch);

    // Quasar's 2x3 and qsr.s1 models also report `quasar`, and must not be drawn on a baked Quasar part.
    const gridMismatch = useMemo(() => {
        if (override.status === 'valid' || reported === null || baked !== null || bakedDesigns.length === 0) {
            return null;
        }
        return { bakedGrids: bakedDesigns.map((design) => design.grid), reported };
    }, [override.status, reported, baked, bakedDesigns]);

    const design = override.status === 'valid' ? override.design : baked;
    const grid = design?.grid ?? reported;
    const overrideProblems = override.status === 'invalid' ? override.problems : null;

    // Reported from an effect rather than the hook body, which runs on every render:
    // `useNodeType` is a consumer and NPE playback re-renders per interval tick, so an
    // inline warn emits a line per frame for the length of the run. #1772
    useEffect(() => {
        if (overrideProblems) {
            // eslint-disable-next-line no-console -- the full problem list, which the toast truncates, is for whoever debugs the report.
            console.error(`Unusable SoC descriptor in report: ${overrideProblems.join('; ')}`);
            return;
        }
        if (gridMismatch) {
            // eslint-disable-next-line no-console -- the toast closes after a few seconds; this keeps the sizes findable.
            console.error(
                `Baked ${arch} SoC ${describeBakedGrids(gridMismatch.bakedGrids)}, ` +
                    `but the report's grid is ${formatGridSize(gridMismatch.reported)}`,
            );
            return;
        }
        if (design === null) {
            // Still worth surfacing: unlike Cluster, these callers have no degraded mode and
            // silently lose every core-type overlay when the arch doesn't resolve.
            // eslint-disable-next-line no-console -- see above.
            console.error(`Unsupported arch: ${arch}`);
        }
    }, [arch, design, overrideProblems, gridMismatch]);

    return { design, grid, overrideProblems, gridMismatch };
};

export const useGetTensorSizesById = (tensorIdList: number[]): { id: number; size: number }[] => {
    const { data: tensors } = useTensors();
    const buffersByOperation = useBuffers(BufferType.L1, false);
    return tensorIdList
        .map((tensorId) => {
            const tensor = tensors?.find((t) => t.id === tensorId);
            if (tensor) {
                const opid = tensor?.producers[0];
                const buffers = buffersByOperation.data?.find((b) => b.id === opid);
                const buffer = buffers?.buffers.find((b) => b.address === tensor.address);
                return { id: tensor.id, size: buffer?.size || null };
            }
            return null;
        })
        .filter((item) => item !== null) as { id: number; size: number }[];
};
// Descriptor "x-y" coordinates as the [y, x] pairs the grid renderer looks cells up by.
const toGridLocations = (locations: string[] | undefined) =>
    locations?.map((loc) =>
        loc
            .split('-')
            .reverse()
            .map((l) => parseInt(l, 10)),
    );

export const useNodeType = (
    arch: DeviceArchitecture,
    socDescriptor?: unknown,
    reportedGrid?: Partial<ChipDesign['grid']>,
) => {
    const {
        design: architecture,
        grid,
        overrideProblems,
        gridMismatch,
    } = useArchitecture(arch, socDescriptor, reportedGrid);

    const cores = useMemo(() => toGridLocations(architecture?.functional_workers), [architecture]);
    const dram = useMemo(() => toGridLocations(architecture?.dram?.flat()), [architecture]);
    const eth = useMemo(() => toGridLocations(architecture?.eth?.flat()), [architecture]);
    const pcie = useMemo(() => toGridLocations(architecture?.pcie), [architecture]);
    const dispatch = useMemo(() => toGridLocations(architecture?.dispatch), [architecture]);

    return { architecture, grid, cores, dram, eth, pcie, dispatch, overrideProblems, gridMismatch };
};

export const PROFILER_FOLDER_QUERY_KEY = 'fetch-profiler-folder-list';

const fetchReportFolderList = async () => {
    const { data } = await axiosInstance.get(Endpoints.PROFILER);

    return data.map(normaliseReportFolder);
};

export const deleteProfiler = async (report: string) => {
    const { data } = await axiosInstance.delete(`${Endpoints.PROFILER}/${report}`);

    return data;
};

export const useReportFolderList = () => {
    return useQuery<ReportFolder[] | null, AxiosError>({
        queryFn: () => fetchReportFolderList(),
        queryKey: [PROFILER_FOLDER_QUERY_KEY],
        initialData: null,
    });
};

export const PERFORMANCE_FOLDER_QUERY_KEY = 'fetch-performance-folder-list';

const fetchPerfFolderList = async () => {
    const { data } = await axiosInstance.get(Endpoints.PERFORMANCE);

    return data;
};

export const deletePerformance = async (report: string) => {
    const { data } = await axiosInstance.delete(`${Endpoints.PERFORMANCE}/${report}`);

    return data;
};

export const usePerfFolderList = () => {
    return useQuery<ReportFolder[] | null, AxiosError>({
        queryFn: () => fetchPerfFolderList(),
        queryKey: [PERFORMANCE_FOLDER_QUERY_KEY],
        initialData: null,
    });
};

const fetchPerfComparisonCandidates = async () => {
    const { data } = await axiosInstance.get<PerfComparisonCandidates>(Endpoints.PERFORMANCE_COMPARISON_CANDIDATES);

    return data;
};

/**
 * @description The reports a comparison can name: those beside the active performance
 * report, which is where `?name=` reads them from. The local listing would offer reports
 * from another directory whenever the active report is remote or was opened by path (#2433).
 */
export const usePerfComparisonCandidates = () => {
    const activeReportId = useAtomValue(activePerformanceReportFolderNameAtom);
    // A folder name is not unique across directories: a local and a synced report can share one.
    const location = useAtomValue(performanceReportLocationAtom);
    // The route is local-only, and comparison is hidden under SERVER_MODE.
    const isServerMode = !!getServerConfig().SERVER_MODE;

    return useQuery<PerfComparisonCandidates, AxiosError>({
        queryFn: () => fetchPerfComparisonCandidates(),
        queryKey: [PERFORMANCE_COMPARISON_CANDIDATES_QUERY_KEY, getOrCreateInstanceId(), activeReportId, location],
        enabled: activeReportId !== null && !isServerMode,
    });
};

// Shared by every operation outside the selected range; callers only read it.
const NO_TENSORS_BY_ADDRESS: Map<number, Tensor> = new Map<number, Tensor>();

export const useCreateTensorsByOperationByIdList = (bufferType: BufferType = BufferType.L1) => {
    // Every operation's buffers, so a buffer that left before the range still clears its address.
    const { data: buffersByOperation, status: buffersStatus } = useBuffers(bufferType, false);
    const { data: operations, status: operationsStatus } = useOperationRecords();
    const operationRange = useAtomValue(selectedOperationRangeAtom);

    const allUniqueBuffersByOperation = useMemo(
        () => (buffersByOperation ? getUniqueBuffersByOperation(buffersByOperation) : undefined),
        [buffersByOperation],
    );

    const allTensorsByOperationByAddress = useMemo(
        (): TensorsByOperationByAddress =>
            operations && allUniqueBuffersByOperation
                ? buildTensorsByOperationByAddress(operations, allUniqueBuffersByOperation)
                : new Map(),
        [operations, allUniqueBuffersByOperation],
    );

    const uniqueBuffersByOperationList = useMemo(
        () =>
            allUniqueBuffersByOperation && operationRange
                ? filterByOperationRange(allUniqueBuffersByOperation, operationRange)
                : allUniqueBuffersByOperation,
        [allUniqueBuffersByOperation, operationRange],
    );

    const tensorsByOperationByAddress = useMemo((): TensorsByOperationByAddress => {
        if (!operationRange) {
            return allTensorsByOperationByAddress;
        }

        return new Map(
            Array.from(allTensorsByOperationByAddress, ([operationId, tensorsByAddress]) => [
                operationId,
                isInOperationRange(operationId, operationRange) ? tensorsByAddress : NO_TENSORS_BY_ADDRESS,
            ]),
        );
    }, [allTensorsByOperationByAddress, operationRange]);

    // The map is empty until both queries settle, so callers need this to tell
    // "nothing here" from "not known yet".
    let status: QueryStatus = 'success';
    if (buffersStatus === 'error' || operationsStatus === 'error') {
        status = 'error';
    } else if (buffersStatus === 'pending' || operationsStatus === 'pending') {
        status = 'pending';
    }

    return {
        tensorListByOperation: tensorsByOperationByAddress,
        uniqueBuffersByOperationList,
        status,
        // Operations outside this range map to an empty `Map`, which reads as empty
        // rather than as unchecked.
        operationRange,
    };
};

export const useGetTensorDeallocationReportByOperation = () => {
    const { tensorListByOperation, status, operationRange } = useCreateTensorsByOperationByIdList();
    const { data: operations } = useOperationRecords();

    const operationNamesById = useMemo(() => {
        const namesById = new Map<number, string>();
        operations?.forEach((operation) => {
            namesById.set(operation.id, operation.name);
        });
        return namesById;
    }, [operations]);

    // Built apart from the status so a settling query doesn't rebuild the reports.
    const { reportsByOpId, reportsByTensorId } = useMemo(
        () =>
            buildLateDeallocationReports({
                tensorsByOperation: tensorListByOperation,
                operationNamesById,
            }),
        [operationNamesById, tensorListByOperation],
    );

    return useMemo(
        () => ({
            lateDeallocationsByOperation: reportsByOpId,
            nonDeallocatedTensorList: reportsByTensorId,
            status,
            operationRange,
        }),
        [reportsByOpId, reportsByTensorId, status, operationRange],
    );
};

const fetchLatestAppVersion = async (): Promise<string | null> => {
    try {
        const response = await axiosInstance.get<string>(Endpoints.LATEST_VERSION);

        return response.data;
    } catch (error) {
        // eslint-disable-next-line no-console
        console.error('Failed to fetch latest app version:', error);
        throw error;
    }
};

export const useGetLatestAppVersion = () => {
    const isServerMode = !!getServerConfig().SERVER_MODE;

    return useQuery<string | null, AxiosError>({
        queryFn: () => fetchLatestAppVersion(),
        queryKey: ['get-latest-app-version'],
        retry: false,
        staleTime: Infinity,
        enabled: !isServerMode,
    });
};
