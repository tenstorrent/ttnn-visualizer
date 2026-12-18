// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

export const L1_DEFAULT_MEMORY_SIZE = 1499136; // 1.43MB   this is a fallback value only for when there is no devices information
// A bank count, whatever the name: what an interleaved L1 buffer spreads over when the device records none.
export const L1_NUM_CORES = 64;
