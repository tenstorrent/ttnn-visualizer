// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { SassString, Value, compileString, sassNull } from 'sass';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
// @ts-expect-error don't have types declaration for sassSvgInliner
import { sassSvgInlinerFactory } from '../src/libs/blueprintjs/sassSvgInliner';

const ICON = [
    "<?xml version='1.0' encoding='utf-8'?>",
    '<!-- A comment the inliner keeps -->',
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>",
    "<path d='M0 0h8v8z'/><path d='M8 8h8v8z'/><circle cx='4' cy='12' r='2'/>",
    '</svg>',
].join('');

let iconDirectory: string;
let svgIcon: (args: Value[]) => SassString;

/** A Sass value written as Sass source, such as Blueprint's `(path: (fill: $white))`, built by Sass itself. */
const sassValue = (source: string) => {
    let value: Value = sassNull;
    compileString(`a { b: capture(${source}); }`, {
        functions: {
            'capture($value)': ([captured]: Value[]) => {
                value = captured;
                return sassNull;
            },
        },
    });
    return value;
};

/** The SVG a call inlines, decoded from its `url("data:...")`, or undefined when it inlined nothing. */
const inline = (path: string, selectors: Value = sassNull) => {
    const { text } = svgIcon([new SassString(path), selectors]);
    const encoded = text.match(/^url\("data:image\/svg\+xml,(.*)"\)$/)?.[1];
    return encoded === undefined ? undefined : decodeURIComponent(encoded);
};

const parseSvg = (svg: string | undefined) => new DOMParser().parseFromString(svg ?? '', 'image/svg+xml');

describe('sassSvgInlinerFactory', () => {
    beforeAll(() => {
        const root = mkdtempSync(join(tmpdir(), 'sass-svg-inliner-'));
        iconDirectory = join(root, 'icons');
        mkdirSync(iconDirectory);
        writeFileSync(join(iconDirectory, 'icon.svg'), ICON);
        writeFileSync(join(iconDirectory, 'not-svg.svg'), "<?xml version='1.0'?><html/>");
        writeFileSync(join(root, 'outside.svg'), ICON);
        svgIcon = sassSvgInlinerFactory(iconDirectory);
    });

    afterAll(() => {
        rmSync(join(iconDirectory, '..'), { recursive: true, force: true });
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('inlines the icon unchanged when given no selectors', () => {
        const svg = inline('icon.svg');

        expect(svg).toBeDefined();
        expect(parseSvg(svg).querySelectorAll('[fill]')).toHaveLength(0);
        expect(svg).toContain('<!-- A comment the inliner keeps -->');
    });

    it('sets each attribute on the elements its selector matches, and only those', () => {
        const svg = parseSvg(inline('icon.svg', sassValue('(path: (fill: red, stroke: blue), circle: (fill: green))')));

        svg.querySelectorAll('path').forEach((path) => {
            expect(path.getAttribute('fill')).toBe('red');
            expect(path.getAttribute('stroke')).toBe('blue');
        });
        expect(svg.querySelector('circle')?.getAttribute('fill')).toBe('green');
        expect(svg.querySelector('circle')?.hasAttribute('stroke')).toBe(false);
    });

    it('keeps the XML declaration well formed when it rewrites the icon', () => {
        const svg = inline('icon.svg', sassValue('(path: (fill: red))'));

        expect(svg).toMatch(/^<\?xml version='1\.0' encoding='utf-8'\?>/);
        expect(parseSvg(svg).querySelector('parsererror')).toBeNull();
    });

    it.each([
        ['a hex colour, keeping its #', '#5f6b7c', '#5f6b7c'],
        ['a colour Sass prints by name', '#ffffff', 'white'],
    ])('writes %s as Sass prints it', (_, colour, printed) => {
        const svg = parseSvg(inline('icon.svg', sassValue(`(path: (fill: ${colour}))`)));

        expect(svg.querySelector('path')?.getAttribute('fill')).toBe(printed);
    });

    it.each([
        ['a missing file', 'missing.svg', sassValue('(path: (fill: red))')],
        ['a file without an <svg>', 'not-svg.svg', sassValue('(path: (fill: red))')],
        ['a path outside its icon directory', '../outside.svg', sassNull],
    ])('inlines nothing and logs an error for %s', (_, path, selectors) => {
        const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});

        expect(svgIcon([new SassString(path), selectors]).text).toBe('');
        expect(consoleError).toHaveBeenCalledOnce();
        expect(consoleError.mock.calls[0][0]).toBe('[sassSvgInliner]');
    });
});
