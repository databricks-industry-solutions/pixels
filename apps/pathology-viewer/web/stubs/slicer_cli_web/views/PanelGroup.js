// SPIKE STUB of @girder/slicer_cli_web/views/PanelGroup: analysis panel disabled.
import View from '@girder/core/views/View';

const PanelGroup = View.extend({
    initialize() {
        this._panelViews = {};
    },
    render() {
        this.$el.empty();
        return this;
    },
    models() {
        return [];
    },
    setAnalysis() {
        return Promise.resolve();
    },
    reset() {
        return this;
    },
    removePanels() {
        return this;
    }
});

export default PanelGroup;
