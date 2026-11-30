# Third-party files in this folder

| File | Package and version | Licence | Source |
|---|---|---|---|
| `htmx.min.js` | htmx.org 2.0.10, `dist/htmx.min.js` | Zero-Clause BSD (0BSD) | https://htmx.org |
| `sse.min.js` | htmx-ext-sse 2.2.4, `dist/sse.min.js` | Zero-Clause BSD (0BSD) | https://htmx.org/extensions/sse |
| `bricolage-grotesque-latin.woff2`, `bricolage-grotesque-latin-ext.woff2` | @fontsource-variable/bricolage-grotesque 5.3.0, `files/bricolage-grotesque-latin-opsz-normal.woff2` and `files/bricolage-grotesque-latin-ext-opsz-normal.woff2` | SIL Open Font License 1.1 | https://github.com/ateliertriay/bricolage |
| `figtree-latin.woff2`, `figtree-latin-ext.woff2` | @fontsource-variable/figtree 5.3.0, `files/figtree-latin-wght-normal.woff2` and `files/figtree-latin-ext-wght-normal.woff2` | SIL Open Font License 1.1 | https://github.com/erikdkennedy/figtree |

The two script files are unmodified copies from the npm packages. Their SHA-384 digests match the
integrity values published on htmx.org:

- `htmx.min.js`: `sha384-H5SrcfygHmAuTDZphMHqBJLc3FhssKjG7w/CeCpFReSfwBWDTKpkzPP8c+cLsK+V`
- `sse.min.js`: `sha384-A986SAtodyH8eg8x8irJnYUk7i9inVQqYigD6qZ9evobksGNIXfeFvDwLSHcp31N`

The four font files are unmodified copies from the npm packages, renamed: the variable fonts (weight, and for
Bricolage Grotesque also optical size), in the Latin and Latin Extended subsets. Bricolage Grotesque is copyright
2022 The Bricolage Grotesque Project Authors and Figtree is copyright 2022 The Figtree Project Authors; both are
used under the SIL Open Font License 1.1 (https://openfontlicense.org), are not sold on their own, and keep their
names. Their SHA-256 digests:

- `bricolage-grotesque-latin.woff2`: `a79fdb52d4a5c76552452f69202add96e287401fff03d3e8c0e38b4dcb5a99cd`
- `bricolage-grotesque-latin-ext.woff2`: `776f6dcaf03636cd69a5802c94808cc8896c0a66c8e9ce0fe147231b6ee01957`
- `figtree-latin.woff2`: `4ba7d3d096695818fe0686be4f1e82c6b05134e18a22260336130335027462dd`
- `figtree-latin-ext.woff2`: `bf7828e2c258cffcfa50a048ee388a36b95bc16b452e8d36fa797635dbe15965`

All of them are served locally so the web UI works without a CDN.
