// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Blueprint's Sass calls a custom `svg-icon()` function to inline a few icons, recoloured, as data URIs. Blueprint
// registers it from its own build scripts, which we don't use, so sassOptions.js registers this one instead.
// See https://github.com/palantir/blueprint/issues/6051

// Adapted from https://github.com/palantir/blueprint/blob/develop/packages/node-build-scripts/src/sass/sassSvgInliner.mjs
/*
 * (c) Copyright 2023 Palantir Technologies Inc. All rights reserved.
 */

/**
 * @fileoverview adapted from a fork of sass-inline-svg which implements dart-sass support
 * @see https://github.com/Liquid-JS/sass-inline-svg/blob/958bd0e27782d46349da7d8a831467257d4130d1/index.js
 */

// @ts-check

import { selectAll, selectOne } from 'css-select';
import serialize from 'dom-serializer';
import { parseDocument } from 'htmlparser2';
import svgToDataUri from 'mini-svg-data-uri';
import { readFileSync } from 'node:fs';
import { isAbsolute, relative, resolve, sep } from 'node:path';
import * as sass from 'sass';

const LOG_PREFIX = '[sassSvgInliner]';

/**
 * The `svg-icon($path, $selectors: null)` Sass function, reading icons relative to `base`. `$selectors` maps CSS
 * selectors to attributes to set on the elements they match, e.g. `(path: (fill: $white))`.
 *
 * @param {string} base
 * @returns {sass.CustomFunction<'sync'>}
 */
export function sassSvgInlinerFactory(base) {
    return function (args) {
        const path = /** @type {sass.SassString} */ (args[0]);
        const selectors = args[1];
        try {
            let svgContents = readFileSync(resolveIconPath(base, path.text), { encoding: 'utf8' });

            if (selectors instanceof sass.SassMap) {
                svgContents = changeStyle(svgContents, selectors);
            }

            return new sass.SassString(`url("${svgToDataUri(svgContents)}")`, { quotes: false });
        } catch (err) {
            console.error(LOG_PREFIX, err);
            return new sass.SassString('');
        }
    };
}

/**
 * The icon file at `path` under `base`, refusing any path that leads outside it.
 *
 * @param {string} base
 * @param {string} path
 * @returns {string}
 */
function resolveIconPath(base, path) {
    const resolvedPath = resolve(base, path);
    const pathFromBase = relative(base, resolvedPath);

    if (pathFromBase === '..' || pathFromBase.startsWith(`..${sep}`) || isAbsolute(pathFromBase)) {
        throw new Error(`Icon path is outside ${base}: ${path}`);
    }

    return resolvedPath;
}

/**
 * Set attributes on the elements of an SVG string that each selector matches.
 *
 * @param {string} source
 * @param {sass.SassMap} selectorsMap
 * @returns {string}
 */
function changeStyle(source, selectorsMap) {
    const document = parseDocument(source, {
        xmlMode: true,
    });
    const svg = selectOne('svg', document.childNodes);

    if (!svg) {
        throw new Error('Invalid svg file');
    }

    const attributesBySelector = mapToObj(selectorsMap);

    Object.entries(attributesBySelector).forEach(([selector, attributes]) => {
        selectAll(selector, svg).forEach((element) => {
            Object.assign(element.attribs, attributes);
        });
    });

    // htmlparser2 reads `<?xml ... ?>` as a directive without its closing `?`, and dom-serializer writes a directive
    // back as `<data>`, so without this the declaration loses its `?>`. Browsers then refuse the whole image.
    document.children.forEach((node) => {
        if (node.type === 'directive' && node.name.startsWith('?') && !node.data.endsWith('?')) {
            node.data = `${node.data}?`;
        }
    });

    return serialize(document, { xmlMode: true });
}

/**
 * @typedef {{ [key: string]: string | SassMapObject }} SassMapObject
 */

/**
 * A Sass map as a JS object, reading strings without their quotes and printing other values as Sass would.
 *
 * @param {sass.SassMap} sassMap
 * @returns {SassMapObject}
 */
function mapToObj(sassMap) {
    const valueByKey = Object.create(null);
    const entriesByKey = sassMap.contents.toJS();

    for (const [key, value] of /** @type {[string, sass.Value][]} */ (Object.entries(entriesByKey))) {
        if (value instanceof sass.SassMap) {
            valueByKey[key] = mapToObj(value);
        } else {
            valueByKey[key] = value instanceof sass.SassString ? value.text : value.toString();
        }
    }

    return valueByKey;
}
