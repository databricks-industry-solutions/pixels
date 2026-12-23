# Pathology viewer — pinned versions

Every upstream version is pinned; upgrades are deliberate so we control when HistomicsUI changes.

**Upgrade procedure:** bump the version + sha256 in `sources.lock.json` and/or the exact version in
`package.json` → `npm ci` → `npm run fetch` → `npm run build` → run the visual check
(`../tests/visual`) → review diffs → update baselines and this file.

## Upstream web-client sources (from wheels; `sources.lock.json`)
| Package | Version |
|---|---|
| histomicsui | 1.8.1 |
| girder-large-image | 1.37.0 |
| girder-large-image-annotation | 1.37.0 |

Python Girder is **not** installed; only the wheels' `web_client/` folders are used.

## npm (exact in `package.json`, locked in `package-lock.json`, `.npmrc save-exact=true`)
| Package | Version |
|---|---|
| @babel/core | 8.1.5 |
| @babel/preset-env | 8.1.5 |
| @egjs/hammerjs | 2.0.17 |
| @girder/core | 3.2.19 |
| @girder/fontello | 5.0.26 |
| @girder/jobs | 3.2.19 |
| babel-loader | 10.1.1 |
| backbone.localstorage | 2.1.0 |
| bluebird | 3.7.2 |
| bootstrap-colorpicker | 2.5.3 |
| bootstrap-submenu | 2.0.4 |
| codemirror | 5.65.21 |
| css-loader | 7.1.5 |
| d3 | 3.5.17 |
| geojs | 1.22.0 |
| js-yaml | 4.1.1 |
| jsonlint-mod | 1.7.6 |
| nib | 1.2.0 |
| petite-vue | 0.4.1 |
| plotly.js | 2.34.0 |
| pug | 2.0.4 |
| pug-loader | 2.4.0 |
| select2 | 4.1.0-rc.0 |
| sinon | 2.4.1 |
| style-loader | 4.0.0 |
| stylus | 0.64.0 |
| stylus-loader | 9.1.1 |
| tinycolor2 | 1.4.2 |
| url-search-params-polyfill | 8.2.5 |
| uuid | 8.3.2 |
| vue | 2.6.14 |
| vue-color | 2.8.2 |
| vue-loader | 15.9.8 |
| vue-style-loader | 4.1.3 |
| vue-template-compiler | 2.6.14 |
| webpack | 5.113.0 |
| webpack-cli | 5.1.4 |
| yaml | 2.9.1 |

Built and verified with Node v25.6.1.
