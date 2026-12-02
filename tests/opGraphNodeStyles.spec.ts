// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

import { describe, expect, it } from 'vitest';
import { getCompiledRules, getCompiledStylesheet } from './helpers/compiledStylesheets';
import { getRuleBody, getStylesheet } from './helpers/stylesheets';

import { EDGE_OVERVIEW_CLASS, GRAPH_ZOOM_VAR } from '../src/components/operation-graph/opGraphZoom';

// Asserted against the stylesheet text because jsdom does not compile SCSS, so
// a rendered node carries the class but none of its declarations.
const STYLESHEET = getStylesheet('src/scss/components/OperationGraphReactFlow.scss');

const ruleBody = (selector: string): string => getRuleBody(STYLESHEET, selector);

describe('op graph selected node styling', () => {
    it('draws selection as a ring in the dedicated selection colour', () => {
        expect(ruleBody('&.op-graph-node-selected')).toMatch(/box-shadow:[^;]*--graph-selected/);
    });

    it('does not borrow a colour that already encodes a relation to the selection', () => {
        // `--graph-focused-node`, `--graph-output-node` and `--graph-output-edge`
        // are all the same hex, so a selection ring in any of them is
        // indistinguishable from the edges leaving the selected node and from
        // the consumer nodes those edges land on. #1809
        expect(ruleBody('&.op-graph-node-selected')).not.toMatch(/--graph-(focused-node|output-node|output-edge)/);
    });

    it('leaves the fill alone so the label keeps its contrast when selected', () => {
        // The selection colour against black body text is 4.25:1, under the 4.5:1
        // floor, and 2.53:1 for the grey file line. Painting it as a fill made a
        // selected node the least readable one on the canvas.
        expect(ruleBody('&.op-graph-node-selected')).not.toContain('background');
    });
});

describe('op graph filter dimming', () => {
    // The direction matters for more than tidiness: React Flow diffs elements by
    // object identity, so the side carrying the class is the side that gets a
    // fresh object on every render. Dimming has to be the container's job and the
    // exemption the matched set's, never the other way round.
    it('dims from the container rather than per non-matching element', () => {
        const body = ruleBody('&.op-graph-filtering');

        expect(body).toMatch(/\.react-flow__node/);
        expect(body).toMatch(/\.react-flow__edge/);
        expect(body).toMatch(/opacity:\s*0?\.\d+/);
    });

    it('exempts the matched set rather than listing the dimmed one', () => {
        const filtering = STYLESHEET.slice(STYLESHEET.indexOf('&.op-graph-filtering'));

        expect(filtering).toMatch(/\.op-graph-node-match[\s,][^}]*opacity:\s*1/s);
        expect(filtering).toMatch(/\.op-graph-edge-match[^}]*opacity:\s*1/s);
    });

    it('fades whole edge groups so a label cannot outlive its edge', () => {
        // The label is a sibling of the path inside the edge group, so an opacity
        // on `.react-flow__edge-path` would leave it bright over a faded edge —
        // which is what the removed inline `opacity` on the `<text>` was for.
        expect(ruleBody('&.op-graph-filtering')).not.toContain('__edge-path');
    });
});

describe('op graph critical path styling', () => {
    const OFF_PATH_DIM_SELECTOR = '&.op-graph-critical-path:not(.op-graph-filtering)';

    it('accents the path before the I/O rules so a focused node keeps its own colours', () => {
        // Both match at the same specificity, so the later rule wins. Order is the
        // only thing keeping the selected node's edges their input/output colour
        // while the rest of the path reads magenta. #1613
        const accent = STYLESHEET.indexOf('.op-graph-edge-critical-path .react-flow__edge-path');
        const inputEdge = STYLESHEET.indexOf('.op-graph-edge-input .react-flow__edge-path');
        const outputEdge = STYLESHEET.indexOf('.op-graph-edge-output .react-flow__edge-path');

        expect(accent).toBeGreaterThan(-1);
        expect(inputEdge).toBeGreaterThan(-1);
        expect(outputEdge).toBeGreaterThan(-1);
        expect(accent).toBeLessThan(inputEdge);
        // Both I/O rules, not just the first: a selected node's outgoing edges
        // have the same claim on their colour as its incoming ones.
        expect(accent).toBeLessThan(outputEdge);
    });

    it('yields the dimming to an active search', () => {
        // Without the `:not()` this rule's extra specificity would beat the
        // filter's 0.18 and quietly weaken search dimming whenever the path is on.
        expect(STYLESHEET).toContain(OFF_PATH_DIM_SELECTOR);
    });

    it('shares the off-path dim with dim-unrelated-edges', () => {
        expect(STYLESHEET).toContain('&.op-graph-dim-unrelated-edges:not(.op-graph-filtering)');
        expect(ruleBody(OFF_PATH_DIM_SELECTOR)).toMatch(/opacity:\s*0\.35/);
    });

    it('exempts the selected node′s own edges from the off-path dim', () => {
        // Clicking a node to read its inputs and outputs would otherwise fade
        // whichever of them sit off the path. Read out of the `:not()` arguments
        // rather than matched as text: a selector list and chained `:not()`s exclude
        // the same set, so asserting one spelling pins the authoring style instead.
        const exclusions = Array.from(ruleBody(OFF_PATH_DIM_SELECTOR).matchAll(/:not\(([^)]*)\)/g))
            .flatMap(([, argument]) => argument.split(','))
            .map((selector) => selector.trim());

        // The path's own edges first: dropping this member dims the feature's
        // central visual along with everything it was meant to stand out from.
        expect(exclusions).toContain('.op-graph-edge-critical-path');
        expect(exclusions).toContain('.op-graph-edge-input');
        expect(exclusions).toContain('.op-graph-edge-output');
    });

    it('dims from the container rather than per off-path element', () => {
        // Same identity argument as the filter above: ~500 off-path edges must not
        // each carry a class.
        const body = ruleBody(OFF_PATH_DIM_SELECTOR);

        expect(body).toMatch(/\.react-flow__edge/);
        expect(body).toMatch(/opacity:\s*0?\.\d+/);
    });

    it('offsets the path outline clear of the selection ring', () => {
        // Outline paints over box-shadow, so an offset inside the ring's radius
        // replaces the selection colour with the path colour on a node that is
        // both. Asserted against the ring's own width so the two can't drift.
        const ringWidth = Number(
            /box-shadow:[^;]*?(\d+)px\s*(?:var|#|rgb)/.exec(ruleBody('&.op-graph-node-selected'))?.[1],
        );
        const outlineOffset = Number(
            /outline-offset:\s*(\d+)px/.exec(ruleBody('.react-flow__node-opNode.op-graph-node-critical-path'))?.[1],
        );

        expect(ringWidth).toBeGreaterThan(0);
        expect(outlineOffset).toBeGreaterThan(ringWidth);
    });
});

// Divided by the published zoom: `non-scaling-stroke` can't help, as the zoom is a CSS transform above the SVG. #1902
describe('op graph critical path at overview zoom', () => {
    const PATH_EDGE = '.react-flow__edge.op-graph-edge-critical-path .react-flow__edge-path';
    const COMPILED_RULES = getCompiledRules(getCompiledStylesheet('src/scss/components/OperationGraphReactFlow.scss'));

    const overviewRule = () => {
        const matches = COMPILED_RULES.filter((rule) =>
            rule.selectors.some(
                (selector) =>
                    selector.includes('.op-graph-edge-critical-path') && selector.includes(`.${EDGE_OVERVIEW_CLASS}`),
            ),
        );
        expect(matches).toHaveLength(1);
        return matches[0];
    };

    it('holds the working-zoom width on screen once the edge is in overview', () => {
        const workingWidth = /stroke-width:\s*(\d+)\s*;/.exec(ruleBody(`${PATH_EDGE} {`))?.[1];
        const heldWidth = new RegExp(
            `stroke-width:\\s*calc\\(\\s*(\\d+)px\\s*/\\s*var\\(${GRAPH_ZOOM_VAR},\\s*1\\)\\s*\\)`,
        ).exec(overviewRule().body)?.[1];

        expect(workingWidth).toBeDefined();
        expect(heldWidth).toBe(workingWidth);
    });

    it('drops the arrowhead where the width is held', () => {
        // One marker sized in stroke widths serves every edge, so at MIN_ZOOM each arrowhead would be ~50x.
        expect(overviewRule().body).toMatch(/marker-end:\s*none/);
    });

    it('leaves the working-zoom accent in graph units, arrowhead included', () => {
        const body = ruleBody(`${PATH_EDGE} {`);

        expect(body).toMatch(/stroke-width:\s*3\s*;/);
        expect(body).not.toContain(GRAPH_ZOOM_VAR);
        expect(body).not.toContain('marker-end');
    });

    it('leaves every other edge to thin out with zoom, so the path keeps its contrast', () => {
        const zoomedOrUnmarked = COMPILED_RULES.filter(
            (rule) => rule.body.includes('marker-end') || /stroke-width:[^;]*var\(/.test(rule.body),
        );

        expect(zoomedOrUnmarked).toEqual([overviewRule()]);
    });
});

describe('block meta line styling', () => {
    it('shares the file line’s declarations so moving off fileIdentifier changed nothing visible', () => {
        // A block has no source file, so its stats line moved off `fileIdentifier`
        // and onto `metaLine` with a class of its own. The two must stay styled
        // together or that rename becomes a visual change. #1944
        const body = ruleBody('.op-graph-node-file,\n    .op-graph-node-meta');

        expect(body).toMatch(/text-overflow:\s*ellipsis/);
        expect(body).toMatch(/white-space:\s*nowrap/);
        expect(body).toMatch(/overflow:\s*hidden/);
        expect(body).toMatch(/font-size:\s*11px/);
    });
});
