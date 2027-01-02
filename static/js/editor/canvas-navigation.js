/** Canvas viewport navigation shared by mouse, pen, and touch input. */
export function isDirectPanIntent(tool, temporaryPan, button = 0) {
  return tool === 'hand' || temporaryPan === true || button === 1;
}

/**
 * Mouse drags only pan from the empty workspace with a direct pan intent
 * (Hand tool, held Space, middle button). With Move and the other edit
 * tools a press in the surrounding area must stay inert — otherwise a
 * slightly-off grab reads as the whole canvas sliding instead of the
 * layer moving. Pen/touch keep the legacy empty-area pan so one-finger
 * navigation still works on tablets.
 */
export function canPanEmptyWorkspace(tool, temporaryPan, button = 0, pointerType = 'mouse') {
  return isDirectPanIntent(tool, temporaryPan, button) || pointerType !== 'mouse';
}

export function nextPanOffset(startPointer, startPan, currentPointer) {
  return {
    x: startPan.x + currentPointer.x - startPointer.x,
    y: startPan.y + currentPointer.y - startPointer.y,
  };
}

export function applyCanvasPan(state, canvasArea, x, y) {
  const panX = Number.isFinite(Number(x)) ? Number(x) : 0;
  const panY = Number.isFinite(Number(y)) ? Number(y) : 0;
  state.panX = panX;
  state.panY = panY;
  canvasArea.dataset.panX = String(panX);
  canvasArea.dataset.panY = String(panY);
  const transform = `translate3d(${panX}px, ${panY}px, 0)${state.viewAngle ? ` rotate(${state.viewAngle}deg)` : ''}`;
  if (state.mainCanvas) state.mainCanvas.style.transform = transform;
  if (state.selectionOverlay) state.selectionOverlay.style.transform = transform;
  if (state.transformOverlay) state.transformOverlay.style.transform = transform;
  return { x: panX, y: panY };
}

export function syncPanCursor(state, canvasArea, panning = false) {
  const ready = state.tool === 'hand' || state.spacePanActive === true;
  canvasArea.classList.toggle('ge-pan-ready', ready && !panning);
  canvasArea.classList.toggle('ge-panning', panning);
}
