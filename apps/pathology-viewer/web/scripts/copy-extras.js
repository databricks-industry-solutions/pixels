// Copy files HistomicsUI / large_image load at runtime (not bundled) to where they look
// for them: <publicPath>/plugins/<plugin>/extra/... (this replaces the plugins'
// webpack.helper.js CopyWebpackPlugin steps from the Girder build).
const fs = require('fs');
const path = require('path');

const web = path.resolve(__dirname, '..');
const built = path.join(web, 'public', 'static', 'built');
const copies = [
    [require.resolve('geojs/geo.lean.min.js'), 'plugins/large_image/extra/geojs.js'],
    [require.resolve('sinon/pkg/sinon.js'), 'plugins/large_image/extra/sinon.js'],
    [require.resolve('plotly.js/dist/plotly.min.js'), 'plugins/histomicsui/extra/plotly.js'],
    [path.join(web, '.web-sources/histomicsui/web_client/static/favicon.png'), 'plugins/histomicsui/favicon.png']
];
for (const [src, rel] of copies) {
    const dest = path.join(built, rel);
    fs.mkdirSync(path.dirname(dest), {recursive: true});
    fs.copyFileSync(src, dest);
    console.log(`copied ${path.relative(web, src)} -> public/static/built/${rel}`);
}
