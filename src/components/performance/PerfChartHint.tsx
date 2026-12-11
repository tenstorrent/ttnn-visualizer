// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { TEST_IDS } from '../../definitions/TestIds';
import 'styles/components/PerfChartHint.scss';

interface PerfChartHintProps {
    text: string;
}

function PerfChartHint({ text }: PerfChartHintProps) {
    return (
        <p
            className='perf-chart-hint'
            data-testid={TEST_IDS.PERF_CHART_HINT}
        >
            {text}
        </p>
    );
}

export default PerfChartHint;
