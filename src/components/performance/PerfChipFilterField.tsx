// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useAtom } from 'jotai';
import MultiSelectField from '../MultiSelectField';
import { TypedPerfTableRow } from '../../model/PerfTable';
import { PERF_CHIP_FILTER_ATOMS, PerfChipFilterKey } from '../../store/app';
import { PERF_CHIP_FILTER_FIELDS } from '../../definitions/PerfChipFilters';

interface PerfChipFilterFieldProps<K extends PerfChipFilterKey> {
    filterKey: K;
    options: TypedPerfTableRow[];
}

const PerfChipFilterField = <K extends PerfChipFilterKey>({ filterKey, options }: PerfChipFilterFieldProps<K>) => {
    const [values, setValues] = useAtom(PERF_CHIP_FILTER_ATOMS[filterKey]);
    const { placeholder, labelFormatter } = PERF_CHIP_FILTER_FIELDS[filterKey];

    return (
        <MultiSelectField<TypedPerfTableRow, K>
            keyName={filterKey}
            options={options}
            labelFormatter={labelFormatter}
            placeholder={placeholder}
            values={values}
            updateHandler={setValues}
        />
    );
};

export default PerfChipFilterField;
