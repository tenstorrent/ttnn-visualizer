// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

export const TEST_IDS = Object.freeze({
    // App shell navigation
    SIDE_NAVIGATION: 'side-navigation',
    SIDE_NAVIGATION_TOGGLE: 'side-navigation-toggle',
    SERVER_MODE_BANNER: 'server-mode-banner',

    // Local folder selector
    LOCAL_FOLDER_SELECTOR_BUTTON: 'local-folder-selector-button',
    LOCAL_SYNC_DISABLED: 'local-sync-disabled',
    LOCAL_PROFILER_UPLOAD: 'local-profiler-upload',
    LOCAL_PERFORMANCE_UPLOAD: 'local-performance-upload',
    LOCAL_PROFILER_STATUS: 'local-profiler-status',
    LOCAL_PERFORMANCE_STATUS: 'local-performance-status',

    // Remote folder selector
    REMOTE_FOLDER_SELECTOR_BUTTON: 'remote-folder-selector-button',
    REMOTE_SYNC_DISABLED: 'remote-sync-disabled',
    REMOTE_SYNC_BUTTON: 'remote-sync-button',

    // MLIR
    MLIR_DISABLED: 'mlir-disabled',
    MLIR_GRAPH: 'mlir-graph',

    // Report-selection dropdown rows, each carrying its own edit/delete actions
    FOLDER_PICKER_ROW: 'folder-picker-row',
    FOLDER_PICKER_LINKED_ONLY_TOGGLE: 'folder-picker-linked-only-toggle',
    REMOTE_CONNECTION_ROW: 'remote-connection-row',
    REMOTE_CONNECTION_PATH_WARNING: 'remote-connection-path-warning',
    MLIR_SERVER_ROW: 'mlir-server-row',

    // Comparison components
    COMPARISON_REPORT_SELECTOR: 'comparison-report-selector',

    // Connection dialogs
    CONNECTION_TEST_RESULTS: 'connection-test-results',
    HOST_KEY_PROMPT: 'host-key-prompt',
    HOST_KEY_TRUST_BUTTON: 'host-key-trust-button',
    HOST_KEY_FINGERPRINT: 'host-key-fingerprint',
    HOST_KEY_COPY_COMMAND: 'host-key-copy-command',
    SSH_CONFIG_BYTE_ORDER_MARK: 'ssh-config-byte-order-mark',

    // Navigation
    ADD_NEW_CONNECTION: 'add-new-connection',
    NO_CONNECTION: 'no-connection',
    FETCH_REMOTE_FOLDERS: 'fetch-remote-folders-list',
    SHOW_OPERATION_SOURCE_BUTTON: 'show-operation-source-button',
    STACK_TRACE_FRAME_LINK: 'stack-trace-frame-link',

    // Performance components
    PERFORMANCE_CHART: 'performance-chart',
    PERFORMANCE_TABLE: 'performance-table',
    PERF_TENSOR_DRAWER: 'perf-tensor-drawer',
    PERF_TENSOR_DRAWER_OPEN_BUTTON: 'perf-tensor-drawer-open-button',
    PERF_TABLE_SKELETON: 'perf-table-skeleton',
    PERF_BOUND_ANALYSIS_COVERAGE: 'perf-bound-analysis-coverage',
    PERF_OP_CATEGORY_BREAKDOWN: 'perf-op-category-breakdown',
    PERF_COLUMN_PICKER: 'perf-column-picker',
    PERF_COLUMN_PICKER_TRIGGER: 'perf-column-picker-trigger',
    PERF_COLUMN_PICKER_RESET: 'perf-column-picker-reset',
    PERF_COLUMN_PICKER_OPTION: 'perf-column-picker-option',
    PERF_DURATION_HISTOGRAM: 'perf-duration-histogram',
    PERF_HEURISTIC_FLAGS: 'perf-heuristic-flags',
    PERF_HEURISTIC_FLAG: 'perf-heuristic-flag',
    PERF_UTILISATION_UNKNOWN: 'perf-utilisation-unknown',
    PERF_ALLOCATION_FAILURE_SUMMARY: 'perf-allocation-failure-summary',
    PERF_COMPARISON_ERROR: 'perf-comparison-error',
    PERF_SIGNPOST_RANGE_IGNORED: 'perf-signpost-range-ignored',
    PERF_CHART_HINT: 'perf-chart-hint',
    PERF_CHART_SOURCE: 'perf-chart-source',
    PERF_CHART_SUBTITLE: 'perf-chart-subtitle',
    PERF_NPE_LINK: 'perf-npe-link',
    PERF_HARDWARE_COUNTERS_SWITCH: 'perf-hardware-counters-switch',
    HARDWARE_COUNTER_TRIGGER: 'hardware-counter-trigger',
    PERF_HARDWARE_COUNTER_TRIGGER: 'perf-hardware-counter-trigger',
    HARDWARE_COUNTER_PANEL: 'hardware-counter-panel',
    HARDWARE_COUNTER_UNIT: 'hardware-counter-unit',
    HARDWARE_COUNTER_EMPTY: 'hardware-counter-empty',
    HARDWARE_COUNTER_MODEL: 'hardware-counter-model',
    HARDWARE_COUNTER_NOTE: 'hardware-counter-note',
    HARDWARE_COUNTER_DEVICE: 'hardware-counter-device',
    PERF_SOURCE_LINE_TABLE: 'perf-source-line-table',
    PERF_SOURCE_LINE_ROW: 'perf-source-line-row',
    PERF_SOURCE_LINE_OPERATIONS: 'perf-source-line-operations',
    PERF_SOURCE_LINE_COMPARISON_NOTICE: 'perf-source-line-comparison-notice',
    PIPELINE_STALLS: 'pipeline-stalls',
    PIPELINE_STALL_SUMMARY: 'pipeline-stall-summary',
    PIPELINE_STALL_NOTE: 'pipeline-stall-note',
    PIPELINE_STALL_THREAD: 'pipeline-stall-thread',
    PIPELINE_STALL_WAITS: 'pipeline-stall-waits',
    PIPELINE_STALL_MATH_PIPELINE: 'pipeline-stall-math-pipeline',
    PIPELINE_STALL_ZERO_WAITS: 'pipeline-stall-zero-waits',
    PIPELINE_STALL_OVERLAP_NOTE: 'pipeline-stall-overlap-note',
    PIPELINE_STALL_COUNTERS_EMPTY: 'pipeline-stall-counters-empty',
    PIPELINE_STALL_CB_WAIT: 'pipeline-stall-cb-wait',
    PIPELINE_STALL_CB_EMPTY: 'pipeline-stall-cb-empty',

    // Allocation failures in the memory report
    ALLOCATION_FAILURE_DETAILS: 'allocation-failure-details',
    OPERATION_ALLOCATION_FAILURE_CALLOUT: 'operation-allocation-failure-callout',
    OPERATION_LIST_ERRORS_ONLY: 'operation-list-errors-only',

    // Late deallocation (Buffer Summary and Operation Details). The badge and
    // rail dot ids are suffixed with the operation id at the call site, the
    // legend marker with the buffer address.
    LATE_DEALLOC_COUNT: 'late-dealloc-count',
    LATE_DEALLOC_BADGE: 'late-dealloc-badge',
    LATE_DEALLOC_LEGEND_MARKER: 'late-dealloc-legend-marker',
    LATE_DEALLOC_RAIL: 'late-dealloc-rail',
    LATE_DEALLOC_RAIL_DOT: 'late-dealloc-rail-dot',

    // Buffer summary top-N annotations, suffixed the same way.
    TOP_N_CONTROLS: 'top-n-controls',
    TOP_N_BADGE: 'top-n-badge',
    TOP_N_RAIL: 'top-n-rail',
    TOP_N_RAIL_DOT: 'top-n-rail-dot',

    // Buffer summary allocation sizes
    ALLOCATION_SIZES: 'allocation-sizes',
    ALLOCATION_SIZE_HISTOGRAM: 'allocation-size-histogram',
    ALLOCATION_SIZE_COUNT: 'allocation-size-count',
    ALLOCATION_TABLE: 'allocation-table',

    // Operation list
    UNATTACHED_ERRORS: 'unattached-errors',

    // General UI
    LOADING_SPINNER: 'loading-spinner',
    ROUTE_LOADING_FALLBACK: 'route-loading-fallback',
    ERROR_MESSAGE: 'error-message',
    SUCCESS_MESSAGE: 'success-message',
    TOAST_FILENAME: 'toast-filename',

    // NPE
    NPE_VIEW: 'npe-view',
    NPE_WINDOWED_VIEW: 'npe-windowed-view',
    NPE_PROCESSING_INITIAL: 'npe-processing-initial',
    NPE_PROCESSING_LOADING: 'npe-processing-loading',
    NPE_PROCESSING_INVALID_VERSION: 'npe-processing-invalid-version',
    NPE_PROCESSING_INVALID_DATA: 'npe-processing-invalid-data',
    NPE_PROCESSING_INVALID_JSON: 'npe-processing-invalid-json',
    NPE_PROCESSING_EMPTY_TRACE: 'npe-processing-empty-trace',
    NPE_PROCESSING_UNHANDLED_ERROR: 'npe-processing-unhandled-error',

    // Device operation arguments dialog
    DEVICE_OPERATION_ARGUMENT: 'device-operation-argument',
    DEVICE_OPERATION_ARGUMENT_TABLE: 'device-operation-argument-table',

    // A memory legend row's size, and the peak L1 load above Device operations
    MEMORY_LEGEND_SIZE: 'memory-legend-size',
    PEAK_L1_MEMORY_LOAD: 'peak-l1-memory-load',
});
