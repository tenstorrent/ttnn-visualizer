// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

let isAvailable: boolean | null = null;

/**
 * Whether this browser can draw a WebGL trace. Without it Plotly replaces a `scattergl` plot with a
 * "WebGL is not supported" panel, so a chart has to stay on SVG instead. Checked once: the answer
 * doesn't change within a page, and each probe costs a WebGL context, of which a page gets few, so the
 * probe's context is released straight away.
 */
export default function isWebGlAvailable(): boolean {
    if (isAvailable === null) {
        try {
            const context = document.createElement('canvas').getContext('webgl');

            context?.getExtension('WEBGL_lose_context')?.loseContext();
            isAvailable = context != null;
        } catch {
            isAvailable = false;
        }
    }

    return isAvailable;
}
