// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Why a footer range value committed with Enter is not what was typed
export const getClampedNote = (committedValue: number) => `Clamped to ${committedValue}`;
export const getKeptNote = (committedValue: number) => `Kept at ${committedValue}`;
export const getNotWholeNumberNote = (committedValue: number) => `Not a whole number, kept ${committedValue}`;
