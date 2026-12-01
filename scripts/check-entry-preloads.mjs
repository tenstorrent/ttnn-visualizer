// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Fails when the built entry page loads a heavy vendor chunk up front. Plotly, vis-network and
// React Flow load with the pages that use them (#2459); one static import from the app shell
// would quietly put them back on every route. Run after `pnpm build`.

import fs from 'fs';
import path from 'path';

const STATIC_DIR = path.resolve(import.meta.dirname, '../backend/ttnn_visualizer/static');
const INDEX_HTML = path.join(STATIC_DIR, 'index.html');
const ASSETS_DIR = path.join(STATIC_DIR, 'assets');
// The `manualChunks` names in vite.config.ts that only pages may load. Blueprint is left out: the shell uses it.
const LAZY_VENDOR_CHUNKS = ['plotly', 'vis', 'xyflow'];
const LAZY_VENDOR_CHUNK = new RegExp(`/assets/(${LAZY_VENDOR_CHUNKS.join('|')})-[^/"]*\\.js`);

if (!fs.existsSync(INDEX_HTML)) {
    console.error(`${INDEX_HTML} not found. Run \`pnpm build\` first.`);
    process.exit(1);
}

// A renamed or merged chunk would match nothing below and pass, so each one has to exist first.
const assets = fs.readdirSync(ASSETS_DIR);
const missing = LAZY_VENDOR_CHUNKS.filter((name) => !assets.some((file) => new RegExp(`^${name}-.*\\.js$`).test(file)));

if (missing.length > 0) {
    console.error(
        `No ${missing.map((name) => `${name}-*.js`).join(', ')} in ${ASSETS_DIR}. If vite.config.ts renamed ` +
            'or merged these chunks, update LAZY_VENDOR_CHUNKS here to match.',
    );
    process.exit(1);
}

const html = fs.readFileSync(INDEX_HTML, 'utf8');
const entryTags = html.match(/<(?:link|script)\b[^>]*>/g) ?? [];
const offending = entryTags.filter((tag) => LAZY_VENDOR_CHUNK.test(tag));

if (offending.length > 0) {
    console.error('The entry page loads chunks that should load only with their pages:');
    offending.forEach((tag) => console.error(`  ${tag}`));
    process.exit(1);
}

console.log(`No lazy vendor chunk in the entry page's ${entryTags.length} script and link tags.`);
