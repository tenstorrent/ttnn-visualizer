// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

// Mirrored as `is_device_operation` in `backend/ttnn_visualizer/agent/scope_outcomes.py`.
export const isDeviceOperation = (name: string): boolean =>
    !name.includes('(torch)') && !name.includes('::') && !name.includes('ttnn.') && name !== '';

// Mirrored as `is_extended_device_operation` in `backend/ttnn_visualizer/agent/scope_outcomes.py`. #2460
export const isExtendedDeviceOperation = (name: string): boolean =>
    !name.includes('(torch)') && (!name.includes('::') || name.includes('Tensor::')) && !name.includes('ttnn.');
