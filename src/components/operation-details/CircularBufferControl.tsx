// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { useId } from 'react';
import { Switch } from '@blueprintjs/core';
import 'styles/components/CircularBufferControl.scss';

interface CircularBufferControlProps {
    /** Why there is nothing to show, or what is missing; `null` when nothing is. */
    note: string | null;
    checked: boolean;
    disabled: boolean;
    onChange: () => void;
}

/**
 * The circular buffers switch with its note as visible text: a disabled switch takes no focus, so a
 * tooltip would leave keyboard users without the reason. #1120
 */
function CircularBufferControl({ note, checked, disabled, onChange }: CircularBufferControlProps) {
    const noteId = useId();

    return (
        <div className='circular-buffer-control'>
            <Switch
                className='circular-buffer-switch'
                label='Show Circular Buffers Details'
                checked={checked}
                disabled={disabled}
                onChange={onChange}
                aria-describedby={note ? noteId : undefined}
            />
            {note && (
                <span
                    id={noteId}
                    className='circular-buffer-note'
                >
                    {note}
                </span>
            )}
        </div>
    );
}

export default CircularBufferControl;
