// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { expect } from 'vitest';
import { GRAPH_ZOOM_VAR } from '../../src/components/operation-graph/opGraphZoom';

// Specs read stylesheets because jsdom does not apply them: a rendered element
// carries its classes but none of their declarations. Paths are anchored on the
// cwd rather than `import.meta.url`, which jsdom serves over http.
//
// Source-text helpers only. Compiling lives in `compiledStylesheets.ts`, so a
// spec that only reads source text does not load Sass.
export const ROOT = process.cwd();

/** A stylesheet's source text, for assertions about how a rule is written. */
export const getStylesheet = (path: string): string => readFileSync(resolve(ROOT, path), { encoding: 'utf8' });

/** The declarations between the first `{` after `selector` and the next `}` in the source text. */
export const getRuleBody = (stylesheet: string, selector: string): string => {
    const start = stylesheet.indexOf(selector);
    expect(start, `${selector} not found`).toBeGreaterThan(-1);
    const open = stylesheet.indexOf('{', start);
    return stylesheet.slice(open + 1, stylesheet.indexOf('}', open));
};

// Built from exported names, so renaming a constant fails the spec rather than matching SCSS nothing writes.
export const varRef = (name: string, fallback?: string): string =>
    `var\\(${name}${fallback === undefined ? '' : `,\\s*${fallback}`}\\)`;

/** `prop` set to a pixel size divided by the published graph zoom, unscaled when none is; captures the size. */
export const dividesByZoom = (prop: string): RegExp =>
    new RegExp(`${prop}:.*calc\\(\\s*(\\d+)px\\s*/\\s*${varRef(GRAPH_ZOOM_VAR, '1')}\\s*\\)`);
