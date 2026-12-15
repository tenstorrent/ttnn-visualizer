// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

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
import { resolve } from 'node:path';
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
        const resolvedPath = resolve(base, path.text);
        try {
            let svgContents = readFileSync(resolvedPath, { encoding: 'utf8' });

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
 * Change the style attributes of an SVG string.
 *
 * @param {string} source
 * @param {sass.SassMap} selectorsMap
 * @returns {string}
 */
function changeStyle(source, selectorsMap) {
    const document = parseDocument(source, {
        xmlMode: true,
    });
    const svg = document ? selectOne('svg', document.childNodes) : null;

    const selectors = mapToObj(selectorsMap);

    if (!svg) {
        throw Error(`${LOG_PREFIX} Invalid svg file`);
    }

    Object.keys(selectors).forEach(function (selector) {
        const elements = selectAll(selector, svg);
        const newAttributes = selectors[selector];

        elements.forEach(function (element) {
            // @ts-ignore -- attribs property does exist
            Object.assign(element.attribs, newAttributes);
        });
    });

    return serialize(document, { xmlMode: true });
}

/**
 * Recursively transforms a Sass map into a JS object.
 *
 * @param {sass.SassMap} sassMap
 * @returns {Record<any, any>}
 */
function mapToObj(sassMap) {
    const obj = Object.create(null);
    const map = sassMap.contents.toJS();

    for (const [key, value] of /** @type {[string, sass.Value][]} */ (Object.entries(map))) {
        obj[key] = value instanceof sass.SassMap ? mapToObj(value) : value.toString();
    }

    return obj;
}
