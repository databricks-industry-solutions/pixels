// SPIKE STUB of @girder/slicer_cli_web/views/Panel (no 1.x package available).
// Mirrors the collapse/expand behaviour HistomicsUI panels rely on.
import $ from 'jquery';
import View from '@girder/core/views/View';

const Panel = View.extend({
    events: {
        'show.bs.collapse': 'expand',
        'hide.bs.collapse': 'collapse',
        'click .s-panel-title-container': '_handleTitleClick'
    },
    initialize(settings) {
        this.spec = (settings || {}).spec || {};
    },
    expand() {
        this.$('.icon-down-open').attr('class', 'icon-up-open');
    },
    collapse() {
        this.$('.icon-up-open').attr('class', 'icon-down-open');
    },
    _handleTitleClick(e) {
        if (!$(e.target).hasClass('s-no-panel-toggle')) {
            this.$('.s-panel-content').collapse('toggle');
        }
    }
});

export default Panel;
