// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { beforeAll, describe, expect, it, vi } from 'vitest';
import { getCompiledRules, getCompiledStylesheet } from './helpers/compiledStylesheets';

// Blueprint inlines a few icons into its CSS through our svg-icon() Sass function, recolouring them on the way.
// The function logs and returns an empty value on any error rather than failing the build, so a broken inliner
// ships blank or wrongly coloured icons with a green build. These checks read the CSS that ships instead.

const STYLESHEET = 'src/scss/_blueprintjs.scss';
const INLINED_ICON = /url\("data:image\/svg\+xml,([^"]*)"\)/;

const getCheckboxIndicatorSelector = (state: string) =>
    `.bp6-control.bp6-checkbox input:${state} ~ .bp6-control-indicator::before`;

// more.svg draws its dots with <circle>s, and Blueprint only recolours `path`, so these ship in the SVG's own colour
const UNRECOLOURED_SELECTORS = ['.bp6-breadcrumbs-collapsed::before', '.bp6-dark .bp6-breadcrumbs-collapsed::before'];

// [selector, fill], from Blueprint's svg-icon() calls and the colours _blueprintjs.scss gives them
const FILL_BY_SELECTOR: [string, string][] = [
    ['.bp6-breadcrumbs > li::after', '#5f6b7c'],
    ['.bp6-dark .bp6-breadcrumbs > li::after', 'white'],
    [getCheckboxIndicatorSelector('checked'), 'white'],
    [getCheckboxIndicatorSelector('indeterminate'), 'white'],
    [getCheckboxIndicatorSelector('checked:not(:disabled)'), '#111418'],
    [getCheckboxIndicatorSelector('indeterminate:not(:disabled)'), '#111418'],
];

interface InlinedIcon {
    selectors: string[];
    svg: string;
}

const compileInlinedIcons = (): InlinedIcon[] =>
    getCompiledRules(getCompiledStylesheet(STYLESHEET)).flatMap(({ selectors, body }) => {
        const svg = body.match(INLINED_ICON)?.[1];
        return svg === undefined ? [] : [{ selectors, svg: decodeURIComponent(svg) }];
    });

const parseSvg = (svg: string) => new DOMParser().parseFromString(svg, 'image/svg+xml');

describe('Blueprint inlined SVG icons', () => {
    let icons: InlinedIcon[];
    let inlinerErrors: unknown[][];

    // One compile for the file. The spy goes on first, as the inliner logs its errors while Sass compiles.
    beforeAll(() => {
        const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
        icons = compileInlinedIcons();
        inlinerErrors = [...consoleError.mock.calls];
        consoleError.mockRestore();
    });

    const getIcon = (selector: string) => icons.find(({ selectors }) => selectors.includes(selector))?.svg;

    it('inline without the inliner logging an error', () => {
        expect(inlinerErrors).toEqual([]);
    });

    it('inline an icon for each selector Blueprint asks for', () => {
        expect(icons.flatMap(({ selectors }) => selectors).sort()).toEqual(
            [...FILL_BY_SELECTOR.map(([selector]) => selector), ...UNRECOLOURED_SELECTORS].sort(),
        );
    });

    it('inline well-formed SVG, which browsers need to draw the image at all', () => {
        icons.forEach(({ svg }) => {
            expect(svg).toMatch(/^<\?xml [^>]*\?>/);
            expect(parseSvg(svg).querySelector('parsererror')).toBeNull();
            expect(parseSvg(svg).documentElement.nodeName).toBe('svg');
        });
    });

    it.each(FILL_BY_SELECTOR)('fill every path of the %s icon with %s', (selector, fill) => {
        const paths = [...parseSvg(getIcon(selector) ?? '').querySelectorAll('path')];

        expect(paths).not.toHaveLength(0);
        paths.forEach((path) => expect(path.getAttribute('fill')).toBe(fill));
    });

    it.each(UNRECOLOURED_SELECTORS)('leave the %s icon, which has no paths, as drawn', (selector) => {
        const svg = parseSvg(getIcon(selector) ?? '');

        expect(svg.querySelectorAll('path')).toHaveLength(0);
        expect(svg.querySelectorAll('[fill]')).toHaveLength(0);
    });
});
