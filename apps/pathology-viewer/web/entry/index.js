// Single bundle standing in for girder_lib + girder_app + plugin bundles.
import '@girder/core/main';
import '@girder/jobs/main';
import '@girder/slicer_cli_web';  // stub: side-effect jQuery plugins only
import '@girder/large_image/main';
import '@girder/large_image_annotation/main';
import '@girder/histomicsui/main';
import '../theme/histomicsui-pixels-theme.css';  // Pixels theme: must stay last
