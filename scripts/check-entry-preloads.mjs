// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Fails when the app shell, or a page that draws no charts or graphs, loads a heavy vendor chunk.
// Plotly, vis-network and React Flow load with the pages that use them (#2459). One static import
// from the shell would put them back on every route, and a shared chunk the bundler forms can pull
// them into a light page without anyone importing them there. Run after `pnpm build`.

import fs from 'fs';
import path from 'path';

// Another build directory can be passed, e.g. to try the check against a doctored copy
const STATIC_DIR = path.resolve(process.argv[2] ?? path.join(import.meta.dirname, '../backend/ttnn_visualizer/static'));
const INDEX_HTML = path.join(STATIC_DIR, 'index.html');
const ASSETS_DIR = path.join(STATIC_DIR, 'assets');
// The `manualChunks` names in vite.config.ts that only pages may load. Blueprint is left out: the shell uses it.
const LAZY_VENDOR_CHUNKS = ['plotly', 'vis', 'xyflow'];
// Pages in src/routes that draw no Plotly chart, vis-network or React Flow graph
const LIGHT_PAGES = ['Operations', 'Tensors', 'NPE', 'MCP', 'Styleguide'];

const chunkName = (file) => file.replace(/-[\w-]{8}\.js$/, '');
const isLazyVendor = (file) => LAZY_VENDOR_CHUNKS.includes(chunkName(file));

const fail = (lines) => {
    lines.forEach((line) => console.error(line));
    process.exit(1);
};

if (!fs.existsSync(INDEX_HTML)) {
    fail([`${INDEX_HTML} not found. Run \`pnpm build\` first.`]);
}

const assets = fs.readdirSync(ASSETS_DIR).filter((file) => file.endsWith('.js'));

// A renamed or merged chunk would match nothing below and pass, so each one has to exist first.
const missing = [...LAZY_VENDOR_CHUNKS, ...LIGHT_PAGES].filter(
    (name) => !assets.some((file) => chunkName(file) === name),
);

if (missing.length > 0) {
    fail([
        `No chunk named ${missing.join(', ')} in ${ASSETS_DIR}. If vite.config.ts or src/routes renamed ` +
            'or merged these, update LAZY_VENDOR_CHUNKS or LIGHT_PAGES here to match.',
    ]);
}

// Static imports only (`from"./x.js"`, `import"./x.js"`); `import("./x.js")` loads on demand.
const STATIC_IMPORT = /(?:from|import)\s*"\.\/([^"]+\.js)"/g;

// Every chunk a chunk loads before it runs, with the chain that reaches each one
function staticClosure(start) {
    const chains = new Map([[start, [start]]]);
    const queue = [start];

    while (queue.length > 0) {
        const file = queue.shift();
        const source = fs.readFileSync(path.join(ASSETS_DIR, file), 'utf8');

        for (const [, imported] of source.matchAll(STATIC_IMPORT)) {
            if (!chains.has(imported)) {
                chains.set(imported, [...chains.get(file), imported]);
                queue.push(imported);
            }
        }
    }

    return chains;
}

const html = fs.readFileSync(INDEX_HTML, 'utf8');
const entryTags = html.match(/<(?:link|script)\b[^>]*>/g) ?? [];
const entryFiles = entryTags.map((tag) => tag.match(/\/assets\/([^/"]+\.js)"/)?.[1]).filter(Boolean);
const starts = [
    ...entryFiles.map((file) => ({ label: 'The entry page', file })),
    ...LIGHT_PAGES.map((name) => ({
        label: `The ${name} page`,
        file: assets.find((file) => chunkName(file) === name),
    })),
];

const problems = starts.flatMap(({ label, file }) =>
    [...staticClosure(file).entries()]
        .filter(([reached]) => isLazyVendor(reached))
        .map(([, chain]) => `  ${label} loads ${chain.at(-1)}: ${chain.join(' -> ')}`),
);

if (problems.length > 0) {
    fail(['Chunks that should load only with the pages that use them load elsewhere:', ...new Set(problems)]);
}

console.log(
    `No lazy vendor chunk reachable from the entry page or the ${LIGHT_PAGES.join(', ')} pages ` +
        `(${starts.length} starting chunks).`,
);
