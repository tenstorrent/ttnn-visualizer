// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import '@testing-library/jest-dom/vitest';
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import PerfChartOpCodePicker from '../src/components/performance/PerfChartOpCodePicker';
import { getPerfChartOpCodePickerName } from '../src/definitions/PerformanceCharts';

const OP_CODES = ['Matmul', 'Conv2d', 'Softmax'];
const CHART_NAME = 'Test chart';

const openPicker = () =>
    fireEvent.click(screen.getByRole('button', { name: getPerfChartOpCodePickerName(CHART_NAME) }));

afterEach(() => {
    cleanup();
});

describe('PerfChartOpCodePicker', () => {
    it('lists exactly the op codes it is given', async () => {
        render(
            <PerfChartOpCodePicker
                opCodes={OP_CODES}
                onOpCodeClick={vi.fn()}
                chartName={CHART_NAME}
            />,
        );

        openPicker();

        const options = await screen.findAllByRole('option');
        expect(options.map((option) => option.textContent)).toEqual(OP_CODES);
    });

    // The prefilter hooks take an options object second, so the event Blueprint passes there must not reach them
    it('passes the chosen op code alone to the handler', async () => {
        const onOpCodeClick = vi.fn();

        render(
            <PerfChartOpCodePicker
                opCodes={OP_CODES}
                onOpCodeClick={onOpCodeClick}
                chartName={CHART_NAME}
            />,
        );

        openPicker();
        const [, conv] = await screen.findAllByRole('option');
        // MenuItem puts the option role on the <li> and its click handler on the item inside it
        fireEvent.click(within(conv).getByText('Conv2d'));

        expect(onOpCodeClick).toHaveBeenCalledTimes(1);
        expect(onOpCodeClick.mock.calls[0]).toEqual(['Conv2d']);
    });

    it('narrows by typed query and selects the highlighted op code with Enter', async () => {
        const onOpCodeClick = vi.fn();

        render(
            <PerfChartOpCodePicker
                opCodes={OP_CODES}
                onOpCodeClick={onOpCodeClick}
                chartName={CHART_NAME}
            />,
        );

        openPicker();
        const input = await screen.findByRole('combobox');
        fireEvent.change(input, { target: { value: 'soft' } });

        expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual(['Softmax']);

        fireEvent.keyDown(input, { key: 'Enter' });
        fireEvent.keyUp(input, { key: 'Enter' });

        expect(onOpCodeClick.mock.calls).toEqual([['Softmax']]);
    });

    it('says so when the query matches no op code', async () => {
        const onOpCodeClick = vi.fn();

        render(
            <PerfChartOpCodePicker
                opCodes={OP_CODES}
                onOpCodeClick={onOpCodeClick}
                chartName={CHART_NAME}
            />,
        );

        openPicker();
        fireEvent.change(await screen.findByRole('combobox'), { target: { value: 'nothing-matches' } });

        expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual(['No results']);

        // The notice is not an op code, so choosing it filters nothing
        fireEvent.click(screen.getByText('No results'));
        expect(onOpCodeClick).not.toHaveBeenCalled();
    });

    it('renders nothing when the chart offers no op codes', () => {
        const { container } = render(
            <PerfChartOpCodePicker
                opCodes={[]}
                onOpCodeClick={vi.fn()}
                chartName={CHART_NAME}
            />,
        );

        expect(container).toBeEmptyDOMElement();
    });
});
