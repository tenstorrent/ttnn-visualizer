// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import type { PerfChipFilterKey } from '../store/app';
import { TypedPerfTableRow } from '../model/PerfTable';
import { BufferTypeLabel } from '../model/BufferType';

const NO_VALUE_LABEL = 'No value';
const RAW_OP_CODE_FILTER_PLACEHOLDER = 'Select Op Codes...';
const BUFFER_TYPE_FILTER_PLACEHOLDER = 'Select Buffer Type...';
const LAYOUT_FILTER_PLACEHOLDER = 'Select Layout...';
const OP_CATEGORY_FILTER_PLACEHOLDER = 'Select Op Category...';
const MATH_FIDELITY_FILTER_PLACEHOLDER = 'Select Math Fidelity...';

interface PerfChipFilterFieldConfig<K extends PerfChipFilterKey> {
    placeholder: string;
    labelFormatter?: (value: TypedPerfTableRow[K]) => string;
}

export const PERF_CHIP_FILTER_FIELDS: { [K in PerfChipFilterKey]: PerfChipFilterFieldConfig<K> } = {
    raw_op_code: { placeholder: RAW_OP_CODE_FILTER_PLACEHOLDER },
    buffer_type: {
        placeholder: BUFFER_TYPE_FILTER_PLACEHOLDER,
        labelFormatter: (value) => (value !== null ? BufferTypeLabel[value] : NO_VALUE_LABEL),
    },
    layout: {
        placeholder: LAYOUT_FILTER_PLACEHOLDER,
        labelFormatter: (value) => value ?? NO_VALUE_LABEL,
    },
    op_category: { placeholder: OP_CATEGORY_FILTER_PLACEHOLDER },
    math_fidelity: { placeholder: MATH_FIDELITY_FILTER_PLACEHOLDER },
};

// Derived from the exhaustive field mapping, in its order, so a new chip filter gets a field
// without a second list to edit. Raw op code is left out: it offers one row per code without
// signposts, records its use and stays visible in the Stacked view, so PerfReport renders it itself.
export const STANDARD_VIEW_CHIP_FILTER_KEYS = (Object.keys(PERF_CHIP_FILTER_FIELDS) as PerfChipFilterKey[]).filter(
    (key) => key !== 'raw_op_code',
);
