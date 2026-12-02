/**
 * Clone tool source readout: the label and the Clear button. Reads the shared
 * `state` store and needs nothing from the coordinator.
 */
import { state } from './state.js';

function _syncCloneSourceUi() {
  const label = document.getElementById('ge-clone-source-label');
  const clear = document.getElementById('ge-clone-source-clear');
  const hasSource = state.cloneSourceX !== null && state.cloneSourceY !== null;
  if (label) label.textContent = hasSource
    ? (state.cloneSampleMode === 'composite' ? 'All visible layers sampled' : 'Active layer sampled')
    : 'No source selected';
  // Match the wand/marquee Clear ✕: always visible, lit up (accent) while a
  // sample source is set, so it is obvious the button has something to clear.
  if (clear) {
    clear.hidden = false;
    clear.classList.toggle('has-selection', hasSource);
  }
}

export {
  _syncCloneSourceUi as syncCloneSourceUi,
};
