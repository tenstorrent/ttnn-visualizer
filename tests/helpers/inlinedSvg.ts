// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// How the svg-icon() Sass function encodes an icon: a URI-encoded SVG in a data URL
const INLINED_SVG = /url\("data:image\/svg\+xml,([^"]*)"\)/;

/** The SVG inlined in a CSS value, decoded, or null when the value inlines none. */
export const decodeInlinedSvg = (css: string): string | null => {
    const encoded = css.match(INLINED_SVG)?.[1];
    return encoded === undefined ? null : decodeURIComponent(encoded);
};

/** An SVG parsed as a browser parses an SVG image, so malformed XML shows up as a parsererror. */
export const parseSvg = (svg: string | null) => new DOMParser().parseFromString(svg ?? '', 'image/svg+xml');
