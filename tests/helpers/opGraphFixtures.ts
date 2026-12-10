// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { fireEvent, screen } from '@testing-library/react';
import { OpGraphBlockAction } from '../../src/definitions/OpGraphBlockAction';
import { type DeviceOperationNode, type Node, NodeType, type OperationDescription } from '../../src/model/APIData';

export const operation = (
    id: number,
    name: string,
    consumers: number[],
    fileIdentifier = `model.py:${id}`,
): OperationDescription =>
    ({
        id,
        name,
        operationFileIdentifier: fileIdentifier,
        // Tensor ids matter once an operation expands: they are how an edge finds
        // the device operation at the far end of the boundary.
        outputs: [{ id: id * 10, shape: 'Shape([1, 32])', consumers }],
        inputs: [],
        arguments: [],
        // The operations endpoint always sends both keys; the info panel reads them.
        stack_trace: null,
        stack_trace_source_file_id: null,
    }) as unknown as OperationDescription;

const tensorNode = (tensorId: number): Node =>
    ({
        id: tensorId,
        node_type: NodeType.tensor,
        params: { tensor_id: tensorId, shape: 'Shape([1, 32])' },
        connections: [],
        inputs: [],
        outputs: [],
        stacking_level: 0,
    }) as unknown as Node;

const deviceFrames = (...names: string[]): DeviceOperationNode[] =>
    names.map((name, index) => {
        const id = index + 1;
        return {
            id,
            node_type: NodeType.function_start,
            params: { name },
            inputs: index === 0 ? [] : [tensorNode(index)],
            outputs: [tensorNode(id)],
            input_tensors: index === 0 ? [] : [index],
            connections: [],
            arguments: [],
            stack_trace: [],
            stacking_level: 0,
        } as unknown as DeviceOperationNode;
    });

export const withDeviceOperations = (op: OperationDescription, names: string[]): OperationDescription =>
    ({ ...op, processedConnections: deviceFrames(...names) }) as OperationDescription;

export const renderedNode = (id: string) => document.querySelector<HTMLElement>(`.react-flow__node[data-id="${id}"]`);

// Enter and Space on a focused button as a browser sends them; jsdom fires no click for a key.
export const pressEnterOn = (chip: HTMLElement) => {
    chip.focus();
    fireEvent.keyDown(chip, { key: 'Enter' });
    fireEvent.click(chip, { detail: 0 });
    fireEvent.keyUp(chip, { key: 'Enter' });
};

export const pressSpaceOn = (chip: HTMLElement) => {
    chip.focus();
    fireEvent.keyDown(chip, { key: ' ' });
    fireEvent.keyUp(chip, { key: ' ' });
    fireEvent.click(chip, { detail: 0 });
};

// A Blueprint button clicks itself on keyup, so unlike `pressEnterOn` this sends no click of its own.
export const pressEnterOnBlueprintButton = (button: HTMLElement) => {
    button.focus();
    fireEvent.keyDown(button, { key: 'Enter' });
    fireEvent.keyUp(button, { key: 'Enter' });
};

// The toolbar's Expand all or Collapse all, under the default grouping by repeats.
export const blockButton = (action: OpGraphBlockAction) =>
    screen.getByRole('button', { name: `${action} all repeats` });

export const hideDeallocateSwitch = () => screen.getByRole('checkbox', { name: 'Hide deallocate ops' });

export const clickWithPointer = (chip: HTMLElement) => {
    fireEvent.mouseDown(chip);
    fireEvent.click(chip, { detail: 1 });
};
