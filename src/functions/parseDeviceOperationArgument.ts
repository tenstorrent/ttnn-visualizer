// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { DeviceMemoryConfig } from '../model/MemoryConfig';
import { getBalancedSpan, parseMemoryConfigDevice } from './parseMemoryConfigDevice';

export enum DeviceArgumentKind {
    TENSORS = 'tensors',
    PARAMS = 'params',
    UNPARSED = 'unparsed',
}

export interface DeviceTensorSummary {
    // Where the tensor sits in its argument, counting from 1, so a tuple's non-tensors keep their place.
    position: number;
    // Where its data lives, such as `Device` or `Host`.
    storage: string | null;
    shape: string | null;
    dtype: string | null;
    memoryConfig: DeviceMemoryConfig | null;
}

export interface ParsedDeviceArgument {
    kind: DeviceArgumentKind;
    // The params struct's name, such as `MatmulParams`; null for tensors, a bare memory config and unparsed arguments.
    label: string | null;
    tensors: DeviceTensorSummary[];
    memoryConfigs: DeviceMemoryConfig[];
}

const TENSOR_PREFIX = 'Tensor(';
const MEMORY_CONFIG_PREFIX = 'MemoryConfig(';
const TENSOR_MEMORY_CONFIG_MARKER = 'memory_config=MemoryConfig(';
const LOGICAL_SHAPE_PATTERN = /logical_shape=Shape\((\[[^\]]*\])\)/;
const DTYPE_PATTERN = /dtype=DataType::(\w+)/;
const STORAGE_PATTERN = /^Tensor\(storage=(\w+?)Storage\(/;
const LABEL_PATTERN = /^([A-Za-z_][\w:]*)\(/;
const BARE_MEMORY_CONFIG_PATTERN = /^(?:tt::tt_metal::)?MemoryConfig\(/;
const OPENERS = new Set(['(', '{', '[']);

const UNPARSED: ParsedDeviceArgument = Object.freeze({
    kind: DeviceArgumentKind.UNPARSED,
    label: null,
    tensors: [],
    memoryConfigs: [],
}) as ParsedDeviceArgument;

/** The parts of `text` between commas outside any bracket, trimmed, or null when a bracket never closes. */
const splitTopLevel = (text: string): string[] | null => {
    const parts: string[] = [];
    let partStart = 0;

    for (let index = 0; index < text.length; index++) {
        const char = text[index];

        if (OPENERS.has(char)) {
            const span = getBalancedSpan(text, index);
            if (span === null) {
                return null;
            }
            index += span.length - 1;
        } else if (char === ',') {
            parts.push(text.slice(partStart, index).trim());
            partStart = index + 1;
        }
    }
    parts.push(text.slice(partStart).trim());

    return parts.filter((part) => part !== '');
};

/** Every `MemoryConfig(...)` in `text`, at any depth, that parses whole. */
const findMemoryConfigs = (text: string): DeviceMemoryConfig[] => {
    const configs: DeviceMemoryConfig[] = [];
    let searchFrom = 0;

    while (searchFrom < text.length) {
        const prefixIndex = text.indexOf(MEMORY_CONFIG_PREFIX, searchFrom);
        if (prefixIndex === -1) {
            break;
        }

        const openIndex = prefixIndex + MEMORY_CONFIG_PREFIX.length - 1;
        const span = getBalancedSpan(text, openIndex);
        const config = span !== null ? parseMemoryConfigDevice(`MemoryConfig${span}`) : null;
        if (config) {
            configs.push(config);
        }
        searchFrom = span !== null ? openIndex + span.length : openIndex + 1;
    }

    return configs;
};

const parseTensor = (text: string, position: number): DeviceTensorSummary => {
    const markerIndex = text.indexOf(TENSOR_MEMORY_CONFIG_MARKER);
    const span =
        markerIndex === -1 ? null : getBalancedSpan(text, markerIndex + TENSOR_MEMORY_CONFIG_MARKER.length - 1);

    return {
        position,
        storage: text.match(STORAGE_PATTERN)?.[1] ?? null,
        shape: text.match(LOGICAL_SHAPE_PATTERN)?.[1] ?? null,
        dtype: text.match(DTYPE_PATTERN)?.[1] ?? null,
        memoryConfig: span !== null ? parseMemoryConfigDevice(`MemoryConfig${span}`) : null,
    };
};

const hasContent = ({ shape, dtype, memoryConfig }: DeviceTensorSummary) =>
    shape !== null || dtype !== null || memoryConfig !== null;

// Each part of an argument with its position in it, counting from 1.
const withTensors = (parts: string[]): ParsedDeviceArgument => {
    const tensors = parts.flatMap((part, index) =>
        part.startsWith(TENSOR_PREFIX) ? [parseTensor(part, index + 1)] : [],
    );

    return tensors.length > 0 && tensors.some(hasContent)
        ? { kind: DeviceArgumentKind.TENSORS, label: null, tensors, memoryConfigs: [] }
        : UNPARSED;
};

/**
 * What a device operation's argument holds that the arguments dialog can show as rows: a
 * tuple of tensors, or the memory configs inside a params struct. Anything else, such as
 * `<AllGatherAsyncParams>` or an older capture's `[ unsupported type , ...]`, is unparsed and
 * shown as written.
 */
export const parseDeviceOperationArgument = (argument: string): ParsedDeviceArgument => {
    const text = argument.trim();

    if (text.startsWith('{') && getBalancedSpan(text, 0)?.length === text.length) {
        const parts = splitTopLevel(text.slice(1, -1));
        return withTensors(parts ?? []);
    }

    if (text.startsWith(TENSOR_PREFIX)) {
        return withTensors([text]);
    }

    const memoryConfigs = findMemoryConfigs(text);
    if (memoryConfigs.length === 0) {
        return UNPARSED;
    }

    // A bare config is its own only memory config, not a struct that holds one.
    const isBareMemoryConfig = memoryConfigs.length === 1 && BARE_MEMORY_CONFIG_PATTERN.test(text);

    return {
        kind: DeviceArgumentKind.PARAMS,
        label: isBareMemoryConfig ? null : (text.match(LABEL_PATTERN)?.[1] ?? null),
        tensors: [],
        memoryConfigs,
    };
};
