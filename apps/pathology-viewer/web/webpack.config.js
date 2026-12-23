const path = require('path');
const webpack = require('webpack');
const {VueLoaderPlugin} = require('vue-loader');

// Upstream web-client sources, extracted by scripts/fetch_web_sources.py (pinned in sources.lock.json)
const SRC = path.resolve(__dirname, '.web-sources');
const NM = path.resolve(__dirname, 'node_modules');

module.exports = {
    mode: process.env.NODE_ENV === 'production' ? 'production' : 'development',
    devtool: false,
    entry: {hui: './entry/index.js'},
    output: {path: path.resolve(__dirname, 'public/static/built'), filename: '[name].js', publicPath: '/static/built/'},
    resolve: {
        modules: [NM, 'node_modules'],
        extensions: ['.js', '.vue', '.json'],
        alias: {
            '@girder/large_image$': path.join(SRC, 'girder_large_image/web_client/index.js'),
            '@girder/large_image': path.join(SRC, 'girder_large_image/web_client'),
            '@girder/large_image_annotation$': path.join(SRC, 'girder_large_image_annotation/web_client/index.js'),
            '@girder/large_image_annotation': path.join(SRC, 'girder_large_image_annotation/web_client'),
            '@girder/histomicsui$': path.join(SRC, 'histomicsui/web_client/index.js'),
            '@girder/histomicsui': path.join(SRC, 'histomicsui/web_client'),
            '@girder/slicer_cli_web': path.resolve(__dirname, 'stubs/slicer_cli_web'),
            vue$: 'vue/dist/vue.js'
        }
    },
    resolveLoader: {modules: [NM]},
    module: {
        rules: [
            {test: /\.js$/, exclude: /node_modules\/(?!@girder)/, use: {loader: 'babel-loader', options: {
                presets: [[require.resolve('@babel/preset-env'), {modules: 'commonjs', targets: 'defaults'}]],
                sourceType: 'unambiguous', assumptions: {constantReexports: true}, cacheDirectory: false}}},
            {test: /\.vue$/, use: 'vue-loader'},
            {test: /\.pug$/, oneOf: [
                {resourceQuery: /^\?vue/, use: [{loader: 'pug-plain-loader'}]},
                {use: [{loader: 'pug-loader'}]}
            ]},
            {test: /\.styl$/, use: ['style-loader', {loader: 'css-loader', options: {esModule: false}}, {loader: 'stylus-loader', options: {stylusOptions: {use: [require('nib')()], import: [], paths: [NM]}}}]},
            {test: /\.css$/, use: ['vue-style-loader', {loader: 'css-loader', options: {esModule: false}}]},
            {test: /\.(png|jpe?g|gif|svg|woff2?|ttf|eot|cur)(\?.*)?$/, type: 'asset/resource'}
        ]
    },
    plugins: [
        new VueLoaderPlugin(),
        new webpack.DefinePlugin({BUILD_TIMESTAMP: Date.now()}),
        new webpack.ProvidePlugin({jQuery: 'jquery', $: 'jquery', 'window.jQuery': 'jquery'})
    ],
    performance: {hints: false}
};
