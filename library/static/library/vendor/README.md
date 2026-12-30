# Vendored Frontend Assets (Offline / Zero-CDN)

All frontend third-party libraries in this directory are self-hosted for 100% offline intranet operation and `ManifestStaticFilesStorage` (`DJANGO_DEBUG=0`) compatibility. No external CDN requests are ever issued.

Every file in this directory (179 files total, including `pdfjs/cmaps/*.bcmap`) is inventory-tracked with exact byte sizes and SHA-256 checksums in [`VENDOR_MANIFEST.json`](./VENDOR_MANIFEST.json).

## Component Inventory

| Component | Version | License | Upstream Origin | Key Files |
|---|---|---|---|---|
| `pdfjs` (`pdfjs-dist`) | `4.10.38` | `Apache-2.0` | `https://www.npmjs.com/package/pdfjs-dist/v/4.10.38` | `pdfjs/pdf.min.mjs`, `pdfjs/pdf.worker.min.mjs`, `pdfjs/LICENSE` |
| `pdfjs-cmaps` (`pdfjs-dist/cmaps`) | `4.10.38` | `BSD-3-Clause` | `https://github.com/adobe-type-tools/cmap-resources` | `pdfjs/cmaps/*.bcmap` (168 files), `pdfjs/cmaps/LICENSE` |
| `mermaid` | `11.17.2` | `MIT` | `https://www.npmjs.com/package/mermaid/v/11.17.2` | `mermaid/mermaid.min.js`, `mermaid/LICENSE` |
| `katex` | `0.16.47` | `MIT` | `https://www.npmjs.com/package/katex/v/0.16.47` | `katex/katex.min.js`, `katex/LICENSE` |

## First-Party Strict-CSP Wrappers

| Wrapper | License | Purpose |
|---|---|---|
| `pdfjs/teaminfo-pdf-viewer.mjs` | `Apache-2.0` | Canvas-only PDF.js renderer with Strict-CSP highlight overlay, text excerpt drawer, continuous/single modes, and reading-progress sync (no `TextLayer`/`AnnotationLayer` inline style mutations). |
| `mermaid/mermaid-frame.js` | `MIT` | Sandboxed `<iframe sandbox="allow-scripts">` Mermaid renderer (`securityLevel: "strict"`, zero inline style mutations). |
| `katex/katex-render.js` | `MIT` | MathML-only KaTeX renderer (`output: "mathml"`, zero inline styles or external webfonts). |

## Primary Checksums (SHA-256)

- `pdfjs/pdf.min.mjs`: `27fc2a057a00f92a4334ad06e17dbd7259912954e9fb7f76400bcca5fd190a9c`
- `pdfjs/pdf.worker.min.mjs`: `1baa1844c89c80a5b2797c916e75ab29254be46d8e9cb53cb6364d7aad84be36`
- `pdfjs/LICENSE`: `0d542e0c8804e39aa7f37eb00da5a762149dc682d7829451287e11b938e94594`
- `pdfjs/cmaps/LICENSE`: `aa92ab5a472974865a96fd4a4e9c13bb41bf6fe1b309cb6b8da48bc9e19839a2`
- `pdfjs/teaminfo-pdf-viewer.mjs`: `a6b80f6de956e0cf8729ff2d1849104b1bc70001f5d17fb6595daa1d9133e382` (127435 bytes)
- `mermaid/mermaid.min.js`: `581ed7d74bd9048d0e3a91363927d72ef22942d7722546b27f7cc29e35390eb`
- `mermaid/LICENSE`: `ec9fb67dcb25eccc416ed56e1aab819222c805a2a4bfe4cb19e7556bf2ffde80`
- `mermaid/mermaid-frame.js`: `afad351e81639db87e82767563b7b9c62391f24ccbfb7e7cc393633399588864`
- `katex/katex.min.js`: `a29d2961d3146de5949d78ac7c1a9d93ae54955bad22a6db4fbe836e88e8bf48`
- `katex/LICENSE`: `766ccc1f306c885aa45542a9846bbd0a505b27a0374f146778171c2254ce18e3`
- `katex/katex-render.js`: `6b44923b76735d134ecc5141f06d1c9dbd57d5a18e7520aa95bf3a02bb77a8c2`

See [`VENDOR_MANIFEST.json`](./VENDOR_MANIFEST.json) for the full 179-file SHA-256 manifest including all 168 `pdfjs/cmaps/*.bcmap` files.

## Verification

Verify disk checksums against `VENDOR_MANIFEST.json`:

```bash
python manage.py test library.tests.test_track_f_supply_chain
```
