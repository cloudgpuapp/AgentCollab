# Third-party files in this folder

| File | Package and version | Licence | Source |
|---|---|---|---|
| `htmx.min.js` | htmx.org 2.0.10, `dist/htmx.min.js` | Zero-Clause BSD (0BSD) | https://htmx.org |
| `sse.min.js` | htmx-ext-sse 2.2.4, `dist/sse.min.js` | Zero-Clause BSD (0BSD) | https://htmx.org/extensions/sse |
| `b612-400.woff2`, `b612-700.woff2` | @fontsource/b612 5.3.0, `files/b612-latin-400-normal.woff2` and `files/b612-latin-700-normal.woff2` | SIL Open Font License 1.1 | https://github.com/polarsys/b612 |

The two script files are unmodified copies from the npm packages. Their SHA-384 digests match the
integrity values published on htmx.org:

- `htmx.min.js`: `sha384-H5SrcfygHmAuTDZphMHqBJLc3FhssKjG7w/CeCpFReSfwBWDTKpkzPP8c+cLsK+V`
- `sse.min.js`: `sha384-A986SAtodyH8eg8x8irJnYUk7i9inVQqYigD6qZ9evobksGNIXfeFvDwLSHcp31N`

The two font files are unmodified copies from the npm package, renamed (Latin subset, regular and bold).
B612 is copyright 2012 The B612 Project Authors and is used under the SIL Open Font License 1.1
(https://openfontlicense.org); it is not sold on its own, and the name is kept. Their SHA-256 digests:

- `b612-400.woff2`: `a96e47feaec40f5b53b6c8e941e87ba7732d7935d47f2a554223585f36c6785d`
- `b612-700.woff2`: `95f39db174588831100e7e32a0329d4f91952a6c28f2fd91f207951e3a8c6788`

All of them are served locally so the web UI works without a CDN.
