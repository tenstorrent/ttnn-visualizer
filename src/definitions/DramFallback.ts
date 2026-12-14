// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Mirrored in `backend/ttnn_visualizer/agent/dram_fallbacks.py`.

/** How a likely L1-to-DRAM fallback was inferred. tt-metal records none of them. */
export enum DramFallbackSignal {
    ARGUMENT_MISMATCH = 'argument_mismatch',
    RETRY_AFTER_FAILURE = 'retry_after_failure',
    IMPLICIT_REQUEST = 'implicit_request',
}

// A script's `try`/`except` retry is usually the next call, but a conversion op can sit
// between the two. A judgement, not a measurement: no report to hand contains a retry.
export const DRAM_FALLBACK_RETRY_WINDOW_OPERATIONS = 3;

// An L1 intermediate says nothing about where the output should go, so an op given only
// that legitimately writes its output to the default DRAM.
export const DRAM_FALLBACK_IGNORED_ARGUMENT_PATTERN = /intermediate/;

// Ops whose output, given no memory config, follows the input's, so an L1 input with DRAM
// outputs means the op downgraded them. Each entry cites the tt-metal source it relies on:
// - `ttnn.split`: `ttnn/cpp/ttnn/operations/data_movement/split/split.cpp` lines 173-306 at
//   `1ea57244bac` (since `44fc8e231c8`, 2026-07-10) mirrors the input and drops to DRAM when
//   more than two L1 chunks won't fit or a sharded input's spec can't be rescaled. From
//   2026-06-27 to 2026-07-10 a sharded input defaulted to DRAM by design. #2096
// A general rule would mostly flag ops whose default output is DRAM, such as `ttnn.conv2d`.
export const DRAM_FALLBACK_INPUT_MIRRORING_OPERATIONS: ReadonlySet<string> = new Set(['ttnn.split']);
