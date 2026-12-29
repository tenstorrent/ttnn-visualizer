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
import { decodeInlinedSvg, parseSvg } from './helpers/inlinedSvg';

const XML_DECLARATION = "<?xml version='1.0' encoding='utf-8'?>";
const DOCTYPE = "<!DOCTYPE svg PUBLIC '-//W3C//DTD SVG 1.1//EN' 'http://www.w3.org/Graphics/SVG/1.1/DTD/svg11.dtd'>";
const SHAPES = [
    "<svg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 16 16'>",
    "<path d='M0 0h8v8z'/><path d='M8 8h8v8z'/><circle cx='4' cy='12' r='2'/>",
    '</svg>',
].join('');

let root: string;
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

/** The SVG a call inlines, decoded, or null when it inlined nothing. */
const inline = (path: string, selectors: Value = sassNull) =>
    decodeInlinedSvg(svgIcon([new SassString(path), selectors]).text);

describe('sassSvgInlinerFactory', () => {
    beforeAll(() => {
        root = mkdtempSync(join(tmpdir(), 'sass-svg-inliner-'));
        const iconDirectory = join(root, 'icons');
        mkdirSync(iconDirectory);
        writeFileSync(join(iconDirectory, 'icon.svg'), `${XML_DECLARATION}${SHAPES}`);
        writeFileSync(join(iconDirectory, 'doctype.svg'), `${XML_DECLARATION}${DOCTYPE}${SHAPES}`);
        writeFileSync(join(iconDirectory, '..dotted.svg'), SHAPES);
        writeFileSync(join(iconDirectory, 'not-svg.svg'), "<?xml version='1.0'?><html/>");
        writeFileSync(join(root, 'outside.svg'), SHAPES);
        svgIcon = sassSvgInlinerFactory(iconDirectory);
    });

    afterAll(() => {
        rmSync(root, { recursive: true, force: true });
    });

    afterEach(() => {
        vi.restoreAllMocks();
    });

    it('inlines the icon as drawn when given no selectors', () => {
        const svg = parseSvg(inline('icon.svg'));

        expect(svg.querySelector('parsererror')).toBeNull();
        expect(svg.querySelectorAll('path')).toHaveLength(2);
        expect(svg.querySelectorAll('[fill]')).toHaveLength(0);
    });

    it('inlines the icon as drawn when $selectors is not a map', () => {
        const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});
        const svg = parseSvg(inline('icon.svg', sassValue('(path, fill)')));

        expect(svg.querySelectorAll('path')).toHaveLength(2);
        expect(svg.querySelectorAll('[fill]')).toHaveLength(0);
        expect(consoleError).not.toHaveBeenCalled();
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

    it.each([
        ['a hex colour, keeping its #', '#5f6b7c', '#5f6b7c'],
        ['a colour Sass prints by name', '#ffffff', 'white'],
        ['a quoted string, without its quotes', '"red"', 'red'],
    ])('writes %s', (_, value, written) => {
        const svg = parseSvg(inline('icon.svg', sassValue(`(path: (fill: ${value}))`)));

        expect(svg.querySelector('path')?.getAttribute('fill')).toBe(written);
    });

    it.each([
        ['an XML declaration', 'icon.svg', XML_DECLARATION],
        ['an XML declaration and a DOCTYPE', 'doctype.svg', `${XML_DECLARATION}${DOCTYPE}`],
    ])('keeps %s well formed when it rewrites the icon', (_, path, prolog) => {
        const svg = inline(path, sassValue('(path: (fill: red))'));

        expect(svg?.startsWith(prolog)).toBe(true);
        expect(parseSvg(svg).querySelector('parsererror')).toBeNull();
    });

    it('reads a file in its icon directory whose name starts with two dots', () => {
        expect(inline('..dotted.svg')).not.toBeNull();
    });

    it.each([
        ['a missing file', 'missing.svg', sassValue('(path: (fill: red))')],
        ['a file without an <svg>', 'not-svg.svg', sassValue('(path: (fill: red))')],
        ['a relative path outside its icon directory', '../outside.svg', sassNull],
        ['an absolute path', '/etc/hosts', sassNull],
    ])('inlines an empty string and logs an error for %s', (_, path, selectors) => {
        const consoleError = vi.spyOn(console, 'error').mockImplementation(() => {});

        expect(svgIcon([new SassString(path), selectors]).text).toBe('');
        expect(consoleError).toHaveBeenCalledOnce();
        expect(consoleError.mock.calls[0][0]).toBe('[sassSvgInliner]');
    });
});
