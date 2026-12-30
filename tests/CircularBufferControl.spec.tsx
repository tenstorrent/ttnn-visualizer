// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { cleanup, fireEvent, render, screen } from '@testing-library/react';
import '@testing-library/jest-dom/vitest';
import { afterEach, describe, expect, it, vi } from 'vitest';
import CircularBufferControl from '../src/components/operation-details/CircularBufferControl';

const NOTE = 'This operation ran from the program cache.';

type ControlProps = Parameters<typeof CircularBufferControl>[0];

const renderControl = (props: Partial<ControlProps>) =>
    render(
        <CircularBufferControl
            note={NOTE}
            checked={false}
            disabled={false}
            onChange={vi.fn()}
            {...props}
        />,
    );

const getSwitch = () => screen.getByRole('checkbox', { name: 'Show Circular Buffers Details' });

afterEach(cleanup);

describe('CircularBufferControl (#1120)', () => {
    // A disabled switch takes no focus, so a tooltip would keep the reason from keyboard users.
    it('shows the reason beside a disabled switch, and describes the switch with it', () => {
        renderControl({ disabled: true });

        expect(getSwitch()).toBeDisabled();
        expect(screen.getByText(NOTE)).toBeVisible();
        expect(getSwitch()).toHaveAccessibleDescription(NOTE);
    });

    it('keeps an enabled switch working beside a note', () => {
        const onChange = vi.fn();
        renderControl({ onChange });

        expect(getSwitch()).toBeEnabled();

        fireEvent.click(getSwitch());

        expect(onChange).toHaveBeenCalledOnce();
    });
});
