// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { TEST_IDS } from '../../definitions/TestIds';
import 'styles/components/PerfChartHint.scss';

/** A hint line, or one with an id so a control can point its `aria-describedby` at it. */
export type PerfChartHintItem = string | { text: string; id: string };

interface PerfChartHintProps {
    text: string;
    id?: string;
}

function PerfChartHint({ text, id }: PerfChartHintProps) {
    return (
        <p
            id={id}
            className='perf-chart-hint'
            data-testid={TEST_IDS.PERF_CHART_HINT}
        >
            {text}
        </p>
    );
}

export default PerfChartHint;
