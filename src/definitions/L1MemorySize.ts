// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

export const L1_DEFAULT_MEMORY_SIZE = 1499136; // 1.43MB   this is a fallback value only for when there is no devices information
export const L1_DEFAULT_BANK_COUNT = 64;
// The allocator rounds each bank's share of an L1 Small buffer up to this, which the `buffers` snapshot doesn't (#2774).
// On every local Wormhole and Blackhole report, L1 Small buffers sit 16 B-aligned and no closer together than this
// rounding, and recent captures' graph nodes record exactly the rounded size.
export const L1_ALIGNMENT_BYTES = 16;
