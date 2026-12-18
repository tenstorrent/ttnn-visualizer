// SPDX-License-Identifier: Apache-2.0
//
// SPDX-FileCopyrightText: © 2025 Tenstorrent AI ULC

import { defineConfig } from 'vite';
import path from 'path';
import react from '@vitejs/plugin-react';
// @ts-expect-error don't have types declaration for sassOptions
import { createSassOptions } from './src/libs/blueprintjs/sassOptions.js';
import packageJson from './package.json' with { type: 'json' };

// https://vitejs.dev/config/
export default defineConfig(({ command }) => {
    return {
        build: {
            // One CSS bundle for production; avoid per-async-chunk CSS splits alongside lazy routes.
            cssCodeSplit: false,
            outDir: './backend/ttnn_visualizer/static/',
            emptyOutDir: true,
            target: 'es2022',
            sourcemap: false,
            reportCompressedSize: false,
            rollupOptions: {
                output: {
                    // scripts/check-entry-preloads.mjs checks plotly, vis and xyflow stay off the entry page by name.
                    manualChunks(id) {
                        if (!id.includes('node_modules')) {
                            return undefined;
                        }
                        if (id.includes('plotly.js') || id.includes('react-plotly.js')) {
                            return 'plotly';
                        }
                        if (
                            id.includes('vis-network') ||
                            id.includes('node_modules/vis-data') ||
                            id.includes('node_modules\\vis-data')
                        ) {
                            return 'vis';
                        }
                        // React Flow's stylesheet is imported from main.tsx; in the xyflow chunk it would pull the JS onto the entry page.
                        if (id.includes('@xyflow') && !/\.css(\?|$)/.test(id)) {
                            return 'xyflow';
                        }
                        if (id.includes('@blueprintjs')) {
                            return 'blueprint';
                        }
                        return undefined;
                    },
                },
            },
        },
        base: command === 'serve' ? '/' : '/static/',
        define: {
            'import.meta.env.APP_VERSION': JSON.stringify(packageJson.version),
        },
        plugins: [react()],
        server: {
            // Refuses framing as Flask does; `vite preview` reuses these unless given its own preview.headers.
            // Must match FRAME_REFUSAL_POLICY and FRAME_REFUSAL_OPTIONS in backend/ttnn_visualizer/app.py.
            headers: {
                'Content-Security-Policy': "frame-ancestors 'none'",
                'X-Frame-Options': 'DENY',
            },
            proxy: {
                '/api': 'http://localhost:8000',
                '/socket.io': {
                    target: 'http://localhost:8000',
                    ws: true,
                },
            },
        },
        resolve: {
            // `styles/` is also wired in tsconfig.json `paths` and tests/helpers/compiledStylesheets.ts;
            // Vitest inherits these through mergeConfig.
            alias: {
                'styles/': `${path.resolve(import.meta.dirname, 'src/scss')}/`,
                '@blueprintjs': path.resolve(import.meta.dirname, './node_modules/@blueprintjs'),
            },
        },
        css: {
            devSourcemap: true,
            preprocessorOptions: {
                scss: createSassOptions(import.meta.dirname),
            },
        },
    };
});
