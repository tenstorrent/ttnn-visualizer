// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { afterEach, describe, expect, it, vi } from 'vitest';
import { getCompiledRules, getCompiledStylesheet } from './helpers/compiledStylesheets';

// Blueprint inlines a few icons into its CSS through our svg-icon() Sass function, recolouring them on the way.
// The function logs and returns an empty value on any error rather than failing the build, so a broken inliner
// ships blank or wrongly coloured icons with a green build. These checks read the CSS that ships instead.

const STYLESHEET = 'src/scss/_blueprintjs.scss';
const INLINED_ICON = /url\("data:image\/svg\+xml,([^"]*)"\)/;
const CHECKBOX_INDICATOR = (state: string) =>
    `.bp6-control.bp6-checkbox input:${state} ~ .bp6-control-indicator::before`;

const compileInlinedIcons = () =>
    getCompiledRules(getCompiledStylesheet(STYLESHEET)).flatMap(({ selectors, body }) => {
        const svg = body.match(INLINED_ICON)?.[1];
        return svg === undefined ? [] : [{ selectors, svg: decodeURIComponent(svg) }];
    });

const iconFor = (icons: ReturnType<typeof compileInlinedIcons>, selector: string) =>
    icons.find(({ selectors }) => selectors.includes(selector))?.svg;

describe('Blueprint inlined SVG icons', () => {
    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('inline without the inliner logging an error', () => {
        const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});

        expect(compileInlinedIcons()).not.toHaveLength(0);
        expect(consoleError).not.toHaveBeenCalled();
    });

    it('apply the fill Blueprint asks for to every icon path', () => {
        const paths = compileInlinedIcons().flatMap(({ svg }) => svg.match(/<path\b[^>]*>/g) ?? []);

        expect(paths).not.toHaveLength(0);
        paths.forEach((path) => expect(path).toMatch(/\bfill='[^']+'/));
    });

    it.each(['checked', 'indeterminate'])('draw the %s checkbox mark in white', (state) => {
        const icon = iconFor(compileInlinedIcons(), CHECKBOX_INDICATOR(state));

        expect(icon).toBeDefined();
        expect(icon).toMatch(/<path\b[^>]*\bfill='white'/);
    });
});
