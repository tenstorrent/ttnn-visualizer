// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2026 Tenstorrent AI ULC

// Fails when the built entry page loads a heavy vendor chunk up front. Plotly, vis-network and
// React Flow load with the pages that use them (#2459); one static import from the app shell
// would quietly put them back on every route. Run after `pnpm build`.

import fs from 'fs';
import path from 'path';

const INDEX_HTML = path.resolve(import.meta.dirname, '../backend/ttnn_visualizer/static/index.html');
const LAZY_VENDOR_CHUNK = /\/assets\/(plotly|vis|xyflow)-[^/"]*\.js/;

if (!fs.existsSync(INDEX_HTML)) {
    console.error(`${INDEX_HTML} not found. Run \`pnpm build\` first.`);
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
