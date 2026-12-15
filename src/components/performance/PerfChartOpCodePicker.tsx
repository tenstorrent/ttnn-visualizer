// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { memo, useCallback } from 'react';
import { Button, MenuItem, Size } from '@blueprintjs/core';
import { IconNames } from '@blueprintjs/icons';
import { ItemPredicate, ItemRenderer, Select } from '@blueprintjs/select';
import {
    OnOpCodeClick,
    PERF_CHART_OP_CODE_PICKER_LABEL,
    getPerfChartOpCodePickerName,
} from '../../definitions/PerformanceCharts';

interface PerfChartOpCodePickerProps {
    /** The op codes a click on the chart can produce, so the picker offers nothing the plot does not. */
    opCodes: string[];
    onOpCodeClick: OnOpCodeClick;
    /** Names the chart in the accessible name, since every picker shows the same visible text. */
    chartName: string;
}

const POPOVER_PROPS = { minimal: true };

const filterOpCode: ItemPredicate<string> = (query, opCode) => opCode.toLowerCase().includes(query.toLowerCase());

const renderOpCode: ItemRenderer<string> = (opCode, { handleClick, handleFocus, modifiers }) => {
    if (!modifiers.matchesPredicate) {
        return null;
    }

    return (
        <MenuItem
            key={opCode}
            active={modifiers.active}
            disabled={modifiers.disabled}
            onClick={handleClick}
            onFocus={handleFocus}
            roleStructure='listoption'
            text={opCode}
        />
    );
};

/**
 * The keyboard path to a chart's op code filter: Plotly traces take no focus, so choosing an op code
 * here stands in for clicking its bar or slice, and lands on the Table tab the same way.
 */
function PerfChartOpCodePicker({ opCodes, onOpCodeClick, chartName }: PerfChartOpCodePickerProps) {
    // onItemSelect also passes the click event, which the prefilter hooks would read as their options.
    const handleItemSelect = useCallback((opCode: string) => onOpCodeClick(opCode), [onOpCodeClick]);

    if (opCodes.length === 0) {
        return null;
    }

    return (
        <Select<string>
            items={opCodes}
            itemRenderer={renderOpCode}
            itemPredicate={filterOpCode}
            filterable
            noResults={
                <MenuItem
                    disabled
                    text='No results'
                    roleStructure='listoption'
                />
            }
            onItemSelect={handleItemSelect}
            popoverProps={POPOVER_PROPS}
        >
            <Button
                icon={IconNames.FILTER}
                endIcon={IconNames.CARET_DOWN}
                size={Size.SMALL}
                text={PERF_CHART_OP_CODE_PICKER_LABEL}
                aria-label={getPerfChartOpCodePickerName(chartName)}
            />
        </Select>
    );
}

export default memo(PerfChartOpCodePicker);
