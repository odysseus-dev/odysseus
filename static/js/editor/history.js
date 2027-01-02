/**
 * Document history: capture, save, restore, undo, redo, the named snapshots and
 * the wiring of the history panel (history-panel.js).
 *
 * Reads and writes the shared `state` store directly. The factory takes the
 * coordinator functions this calls. It is created once per page, so the snapshot
 * id counter keeps running across editor sessions.
 */
import { state } from './state.js';
import { normalizeEffect as _normalizeEffect } from './effects.js';
import { normalizeAdjustmentData as _normalizeAdjustmentData } from './adjustment-layer.js';
import { invalidateWandCache as _invalidateWandCache } from './wand-selection.js';
import { cloneDocumentValue as _cloneDocumentValue } from './document-codec.js';
import {
  snapshotByteSize as _snapshotByteSize,
  shareSnapshotPixels as _shareSnapshotPixels,
  trimHistoryStack as _trimHistoryStack,
} from './history-budget.js';
import { normalizeTextData as _normalizeTextData } from './text-layer.js';
import { normalizeShapeData as _normalizeShapeData } from './shape-layer.js';
import { createPlacedData as _createPlacedData, renderPlacedLayer as _renderPlacedLayer } from './placed-layer.js';
import { normalizeBlendIf as _normalizeBlendIf } from './blend-if.js';
import { normalizeLayerLocks as _normalizeLayerLocks, normalizeLayerGroups as _normalizeLayerGroups } from './layer-groups.js';
import { normalizeLayerClipping as _normalizeLayerClipping } from './layer-clipping.js';
import { getActiveMaskLayer as _getActiveMaskLayer } from './layer-model.js';
import { createHistoryPanel } from './history-panel.js';
import { undoLimits } from './preferences.js';

function _trimHistory(stack) {
  const { entries, bytes } = undoLimits();
  return _trimHistoryStack(stack, entries, bytes);
}

// Undo/Redo snapshots are raw RGBA data, so entry count alone is not a safe
// bound for large layered documents. history-budget.js applies both limits.

export function createHistory({
  composite,
  _syncToolClearIndicators,
  _renderLayerPanel,
  _fitZoom,
  _strokeTool,
  _schedulePersist,
  _setDraftStatus,
  _draftSavingDisabled,
  _renderSavedSelectionsMenu,
  _precisionGuides,
}) {
  function _snapshotState(options = {}) {
    // Selection-only changes (pen/marquee/wand) do not touch layer pixels, so
    // reuse the previous snapshot's ImageData instead of re-reading every layer
    // — getImageData is the dominant cost of a pen close on a large canvas.
    const reuse = options.selectionOnly ? state.undoStack.at(-1) : null;
    const prevLayers = new Map((reuse?.layers || []).map(layer => [layer.id, layer]));
    let wand = null;
    if (state.wandMask) {
      try {
        const wctx = state.wandMask.getContext('2d');
        wand = {
          layerId: state.wandLayerId,
          space: state.wandMaskSpace || 'layer',
          source: state.selectionSource || null,
          w: state.wandMask.width,
          h: state.wandMask.height,
          imageData: wctx.getImageData(0, 0, state.wandMask.width, state.wandMask.height),
          seed: state.wandLastSeed ? { ...state.wandLastSeed } : null,
        };
      } catch {}
    }
    const snapshot = {
      imgWidth: state.imgWidth,
      imgHeight: state.imgHeight,
      activeLayerId: state.activeLayerId,
      selectedLayerIds: [...(state.selectedLayerIds || [])],
      selectionAnchorId: state.selectionAnchorId || null,
      layerGroups: (state.layerGroups || []).map(group => ({
        id: group.id,
        name: group.name,
        layerIds: [...(group.layerIds || [])],
        parentId: group.parentId || null,
        visible: group.visible !== false,
        opacity: group.opacity,
        blendMode: group.blendMode,
        locked: !!group.locked,
        collapsed: !!group.collapsed,
        activeMaskId: group.activeMaskId || null,
        effects: (group.effects || []).map(effect => _cloneDocumentValue(_normalizeEffect(effect), null)),
        masks: (group.masks || []).map(mask => {
          let imageData = null;
          try { imageData = mask.ctx.getImageData(0, 0, mask.canvas.width, mask.canvas.height); } catch {}
          return {
            id: mask.id,
            name: mask.name,
            visible: mask.visible !== false,
            mode: 'group',
            space: 'document',
            canvasW: mask.canvas.width,
            canvasH: mask.canvas.height,
            imageData,
          };
        }),
      })),
      activeGroupId: state.activeGroupId || null,
      nextLayerId: state.nextLayerId,
      wand,
      savedSelections: (state.savedSelections || []).map(selection => {
        let imageData = null;
        try { imageData = selection.canvas.getContext('2d').getImageData(0, 0, selection.canvas.width, selection.canvas.height); } catch {}
        return { id: selection.id, name: selection.name, w: selection.canvas.width, h: selection.canvas.height, imageData };
      }),
      lastSelection: (() => {
        const canvas = state.lastSelection?.canvas;
        if (!canvas) return null;
        let imageData = null;
        try { imageData = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height); } catch {}
        return { w: canvas.width, h: canvas.height, imageData };
      })(),
      nextSavedSelectionId: state.nextSavedSelectionId,
      lassoPoints: (state.lassoPoints || []).map(point => ({ ...point })),
      lassoActive: !!state.lassoActive,
      guides: {
        vertical: [...(state.guides?.vertical || [])],
        horizontal: [...(state.guides?.horizontal || [])],
      },
      layers: state.layers.map(l => {
        // getImageData throws on a 0-sized canvas — guard so a single
        // broken layer/mask can't take down the whole snapshot (which
        // would silently break undo/redo for brush strokes etc.).
        const prevLayer = prevLayers.get(l.id);
        let imageData = null;
        if (prevLayer && prevLayer.canvasW === l.canvas.width && prevLayer.canvasH === l.canvas.height && prevLayer.imageData) {
          imageData = prevLayer.imageData;
        } else {
          try {
            if (l.canvas.width > 0 && l.canvas.height > 0) {
              imageData = l.ctx.getImageData(0, 0, l.canvas.width, l.canvas.height);
            }
          } catch (_) { /* keep imageData=null, restore will skip */ }
        }
        let placed = null;
        if (l.kind === 'placed' && l.placed?.sourceCanvas) {
          let sourceImageData = null;
          const prevPlaced = prevLayer?.placed;
          if (prevPlaced && prevPlaced.sourceW === l.placed.sourceCanvas.width
              && prevPlaced.sourceH === l.placed.sourceCanvas.height && prevPlaced.sourceImageData) {
            sourceImageData = prevPlaced.sourceImageData;
          } else {
            try {
              sourceImageData = l.placed.sourceCanvas.getContext('2d').getImageData(
                0, 0, l.placed.sourceCanvas.width, l.placed.sourceCanvas.height,
              );
            } catch {}
          }
          placed = {
            sourceW: l.placed.sourceCanvas.width,
            sourceH: l.placed.sourceCanvas.height,
            sourceImageData,
            sourceName: l.placed.sourceName || 'Placed image',
            matrix: Array.isArray(l.placed.matrix) ? [...l.placed.matrix] : [1, 0, 0, 1, 0, 0],
          };
        }
        return {
          id: l.id, name: l.name, visible: l.visible, opacity: l.opacity, locked: l.locked,
          locks: _normalizeLayerLocks(l.locks),
          clipped: !!l.clipped,
          blendMode: l.blendMode || 'source-over',
          blendIf: _normalizeBlendIf(l.blendIf),
          kind: l.kind || 'raster',
          text: _cloneDocumentValue(l.text, null),
          shape: _cloneDocumentValue(l.shape, null),
          adjustment: _cloneDocumentValue(l.adjustment, null),
          effects: (l.effects || []).map(effect => {
            const normalized = _normalizeEffect(effect);
            const mask = effect?.mask;
            if (!mask?.canvas) return normalized;
            let imageData = null;
            try { imageData = mask.ctx.getImageData(0, 0, mask.canvas.width, mask.canvas.height); } catch {}
            return {
              ...normalized,
              mask: {
                id: mask.id,
                name: mask.name || 'Effect Mask',
                visible: mask.visible !== false,
                canvasW: mask.canvas.width,
                canvasH: mask.canvas.height,
                imageData,
              },
            };
          }),
          placed,
          canvasW: l.canvas.width,
          canvasH: l.canvas.height,
          imageData,
          offset: { ...(state.layerOffsets.get(l.id) || { x: 0, y: 0 }) },
          adjustments: (() => {
            try { return JSON.parse(JSON.stringify(l.adjustments || {})); }
            catch (e) { console.error('[gallery] adjustments not serializable, dropping from snapshot:', e); return {}; }
          })(),
          // Deep-clone defensively — a non-serializable / circular value here
          // would throw out of the whole snapshot (and historically aborted
          // every mutating op). Fall back to [] rather than blow up.
          adjLayers: (() => {
            try { return l.adjLayers ? JSON.parse(JSON.stringify(l.adjLayers)) : []; }
            catch (e) { console.error('[gallery] adjLayers not serializable, dropping from snapshot:', e); return []; }
          })(),
          masks: (l.masks || []).map(m => {
            let mImageData = null;
            const prevMask = prevLayer?.masks?.find(mask => mask.id === m.id);
            if (prevMask && prevMask.canvasW === m.canvas.width && prevMask.canvasH === m.canvas.height && prevMask.imageData) {
              mImageData = prevMask.imageData;
            } else {
              try {
                if (m.canvas.width > 0 && m.canvas.height > 0) {
                  mImageData = m.ctx.getImageData(0, 0, m.canvas.width, m.canvas.height);
                }
              } catch (_) {}
            }
            return {
              id: m.id,
              name: m.name,
              visible: m.visible !== false,
              mode: m.mode || 'selection',
              space: m.space || (m.mode === 'layer' ? 'layer' : 'document'),
              linked: m.mode === 'layer' ? m.linked !== false : true,
              offset: { x: Number(m.offset?.x) || 0, y: Number(m.offset?.y) || 0 },
              canvasW: m.canvas.width,
              canvasH: m.canvas.height,
              imageData: mImageData,
            };
          }),
          activeMaskId: l.activeMaskId || null,
          isBase: !!l.isBase,
        };
      }),
    };
    snapshot._bytes = _snapshotByteSize(snapshot);
    return snapshot;
  }

  function _saveState(label, options = {}) {
    // saveState() runs FIRST in every mutating op (import, paste, copy,
    // merge, mask, delete, brush, …). If anything here throws, the whole
    // operation aborts before its real work runs — which silently breaks
    // import ("no layer created") and every layer button. So each step is
    // isolated: a history-snapshot failure must degrade (lose one undo
    // step) rather than kill the user's action.
    try {
      const snap = _shareSnapshotPixels(_snapshotState(options), state.undoStack.at(-1));
      snap._label = label || 'Edit';
      snap._ts = Date.now();
      state.undoStack.push(snap);
      _trimHistory(state.undoStack);
      state.redoStack = [];
    } catch (e) {
      console.error('[gallery] saveState snapshot failed (continuing without this undo step):', e);
    }
    try { _invalidateWandCache(); } catch (e) { console.error('[gallery] invalidateWandCache:', e); }
    try {
      state.documentRevision = (state.documentRevision || 0) + 1;
      state.persistDirty = true;
      _setDraftStatus('Unsaved', 'dirty');
      if (!_draftSavingDisabled()) {
        _schedulePersist();
      }
    } catch (e) { console.error('[gallery] schedulePersist:', e); }
    try { _refreshHistoryPanelIfOpen(); } catch (e) { console.error('[gallery] refreshHistoryPanel:', e); }
  }

  function _restoreState(snap) {
    // Restore canvas dimensions first so layer imageData fits cleanly. This
    // is what makes Ctrl+Z work for crops (which change the main canvas
    // size) in addition to paint strokes.
    const dimsChanged = snap.imgWidth && snap.imgHeight &&
      (snap.imgWidth !== state.imgWidth || snap.imgHeight !== state.imgHeight);
    if (snap.imgWidth && snap.imgHeight) {
      state.imgWidth = snap.imgWidth;
      state.imgHeight = snap.imgHeight;
      if (state.mainCanvas) {
        state.mainCanvas.width = snap.imgWidth;
        state.mainCanvas.height = snap.imgHeight;
      }
      if (state.maskCanvas) {
        state.maskCanvas.width = snap.imgWidth;
        state.maskCanvas.height = snap.imgHeight;
      }
    }
    const layerStates = snap.layers || snap;
    // Rebuild the state.layers array from the snapshot order. This lets Ctrl+Z
    // restore deleted layers (previously the loop only updated existing
    // ones and silently dropped any layer the snapshot still knew about).
    // Layers absent from the snapshot are dropped — that's the desired
    // behavior for undoing an "+Add" or a paste.
    const _existingById = new Map(state.layers.map(l => [l.id, l]));
    const _rebuilt = [];
    for (const s of layerStates) {
      let layer = _existingById.get(s.id);
      if (!layer) {
        // Layer was deleted (or merged away). Recreate it from the
        // snapshot's ImageData so Ctrl+Z brings it back.
        const c = document.createElement('canvas');
        c.width = s.canvasW || state.imgWidth;
        c.height = s.canvasH || state.imgHeight;
        layer = { id: s.id, name: s.name, canvas: c, ctx: c.getContext('2d'),
                  visible: true, opacity: 1, locked: false,
                  locks: { pixels: false, transparency: false, position: false } };
      } else {
        _existingById.delete(s.id);
      }
      layer.name = s.name;
      layer.visible = s.visible;
      layer.opacity = s.opacity;
      layer.locked = s.locked;
      layer.locks = _normalizeLayerLocks(s.locks);
      layer.clipped = !!s.clipped;
      layer.blendMode = s.blendMode || 'source-over';
      layer.blendIf = _normalizeBlendIf(s.blendIf);
      layer.kind = s.kind || 'raster';
      layer.text = layer.kind === 'text' ? _normalizeTextData(s.text) : null;
      layer.shape = layer.kind === 'shape' ? _normalizeShapeData(s.shape) : null;
      layer.adjustment = layer.kind === 'adjustment' ? _normalizeAdjustmentData(s.adjustment) : null;
      layer.placed = null;
      layer.adjustments = s.adjustments
        ? JSON.parse(JSON.stringify(s.adjustments))
        : layer.adjustments;
      // Restore the retained FX list (and drop any live preview) so undoing an
      // "add effect" step actually removes it. The rebuild path used to leave
      // layer.effects untouched, so a freshly added gradient survived Ctrl+Z.
      layer.effects = Array.isArray(s.effects)
        ? s.effects.map(effect => _normalizeEffect(effect))
        : [];
      layer._effectPreview = null;
      if (s.canvasW && s.canvasH) {
        layer.canvas.width = s.canvasW;
        layer.canvas.height = s.canvasH;
      }
      try { if (s.imageData) layer.ctx.putImageData(s.imageData, 0, 0); } catch (_) {}
      state.layerOffsets.set(layer.id, { ...s.offset });
      if (layer.kind === 'placed' && s.placed?.sourceImageData) {
        const sourceCanvas = document.createElement('canvas');
        sourceCanvas.width = s.placed.sourceW;
        sourceCanvas.height = s.placed.sourceH;
        sourceCanvas.getContext('2d').putImageData(s.placed.sourceImageData, 0, 0);
        layer.placed = _createPlacedData(sourceCanvas, s.placed.matrix, s.placed.sourceName);
        const rendered = _renderPlacedLayer(layer);
        if (rendered) state.layerOffsets.set(layer.id, rendered.offset);
      } else if (layer.kind === 'placed') {
        // Old history entries have only a preview. Keep their visible pixels
        // rather than leaving a broken placed-layer shell.
        layer.kind = 'raster';
      }
      // Restore adjustment sub-layers + invalidate the composite cache
      // so the live render reflects the rolled-back FX state.
      layer.adjLayers = s.adjLayers ? JSON.parse(JSON.stringify(s.adjLayers)) : [];
      if (s.isBase !== undefined) layer.isBase = s.isBase;
      // Restore mask sub-layers — rebuild each mask's canvas from the
      // snapshot's imageData. We don't reuse old mask canvases (snapshot
      // dims might differ after a transform) so a fresh canvas is safer.
      layer.masks = (s.masks || []).map(ms => {
        const mc = document.createElement('canvas');
        mc.width = ms.canvasW || state.imgWidth;
        mc.height = ms.canvasH || state.imgHeight;
        const mctx = mc.getContext('2d');
        try { if (ms.imageData) mctx.putImageData(ms.imageData, 0, 0); } catch {}
        return {
          id: ms.id, name: ms.name, canvas: mc, ctx: mctx,
          visible: ms.visible !== false,
          mode: ms.mode || 'selection',
          space: ms.space || (ms.mode === 'layer' ? 'layer' : 'document'),
          linked: ms.mode === 'layer' ? ms.linked !== false : true,
          offset: { x: Number(ms.offset?.x) || 0, y: Number(ms.offset?.y) || 0 },
        };
      });
      layer.activeMaskId = s.activeMaskId || (layer.masks[0]?.id ?? null);
      layer._adjFinal = null;
      layer._adjFinalKey = null;
      layer._stagedAdj = null;
      layer._editingAdjId = null;
      _rebuilt.push(layer);
    }
    // Drop any layer that's no longer in the snapshot.
    for (const lost of _existingById.values()) state.layerOffsets.delete(lost.id);
    state.layers = _rebuilt;
    state.nextLayerId = Number.isFinite(snap.nextLayerId) ? snap.nextLayerId : state.nextLayerId;
    state.activeLayerId = snap.activeLayerId || state.activeLayerId;
    state.selectedLayerIds = (snap.selectedLayerIds || [state.activeLayerId]).filter(id =>
      state.layers.some(layer => layer.id === id)
    );
    state.selectionAnchorId = snap.selectionAnchorId || state.activeLayerId;
    state.layerGroups = (snap.layerGroups || []).map(group => ({
      ...group,
      effects: Array.isArray(group.effects) ? group.effects.map(effect => _normalizeEffect(effect)) : [],
      masks: (group.masks || []).map(mask => {
        const canvas = document.createElement('canvas');
        canvas.width = mask.canvasW || state.imgWidth;
        canvas.height = mask.canvasH || state.imgHeight;
        const ctx = canvas.getContext('2d');
        try { if (mask.imageData) ctx.putImageData(mask.imageData, 0, 0); } catch {}
        return { ...mask, mode: 'group', space: 'document', canvas, ctx };
      }),
    }));
    state.activeGroupId = snap.activeGroupId || null;
    _normalizeLayerGroups(state);
    _normalizeLayerClipping(state);
    state.lassoPoints = (snap.lassoPoints || []).map(point => ({ ...point }));
    state.lassoActive = !!snap.lassoActive;
    state.guides = {
      vertical: [...(snap.guides?.vertical || [])],
      horizontal: [...(snap.guides?.horizontal || [])],
    };
    if (!state.layers.find(l => l.id === state.activeLayerId) && state.layers.length) {
      state.activeLayerId = state.layers[state.layers.length - 1].id;
    }
    // Repoint the global mask plumbing at the active parent's active
    // mask sub-layer (if any) — undo can swap the actual canvas object.
    {
      const m = _getActiveMaskLayer();
      if (m) { state.maskCanvas = m.canvas; state.maskCtx = m.ctx; }
      else { state.maskCanvas = null; state.maskCtx = null; }
    }
    // Restore wand selection (or clear it if the snapshot had none).
    if (snap.wand && snap.wand.imageData) {
      const mc = document.createElement('canvas');
      mc.width = snap.wand.w;
      mc.height = snap.wand.h;
      mc.getContext('2d').putImageData(snap.wand.imageData, 0, 0);
      state.wandMask = mc;
      state.wandLayerId = snap.wand.layerId;
      state.wandMaskSpace = snap.wand.space || 'layer';
      state.selectionSource = snap.wand.source || null;
      state.wandLastSeed = snap.wand.seed ? { ...snap.wand.seed } : null;
    } else {
      state.wandMask = null;
      state.wandLayerId = null;
      state.wandMaskSpace = 'layer';
      state.selectionSource = null;
      state.wandLastSeed = null;
    }
    state.savedSelections = (snap.savedSelections || []).map(saved => {
      const canvas = document.createElement('canvas');
      canvas.width = saved.w || state.imgWidth;
      canvas.height = saved.h || state.imgHeight;
      try { if (saved.imageData) canvas.getContext('2d').putImageData(saved.imageData, 0, 0); } catch {}
      return { id: saved.id, name: saved.name, canvas };
    });
    if (snap.lastSelection?.imageData) {
      const canvas = document.createElement('canvas');
      canvas.width = snap.lastSelection.w || state.imgWidth;
      canvas.height = snap.lastSelection.h || state.imgHeight;
      canvas.getContext('2d').putImageData(snap.lastSelection.imageData, 0, 0);
      state.lastSelection = { canvas };
    } else state.lastSelection = null;
    state.nextSavedSelectionId = Number.isFinite(snap.nextSavedSelectionId) ? snap.nextSavedSelectionId : 1;
    _renderSavedSelectionsMenu?.();
    composite();
    _precisionGuides?.redrawRulers();
    _renderLayerPanel();
    _syncToolClearIndicators();
    // Refit the viewport when canvas size changed (crop undo/redo) so the
    // user sees the full restored image, not the zoomed-in upper-left
    // corner left over from the previous fit.
    if (dimsChanged) _fitZoom();
    // Update the topbar canvas-size badge directly (the helper is scoped
    // inside _buildEditor, so we touch the DOM here).
    const sizeLabel = document.getElementById('ge-canvas-size');
    if (sizeLabel) sizeLabel.textContent = `${state.imgWidth}×${state.imgHeight} px`;
    state.rembgLiveLayer = null;
    state.rembgLiveSnap = null;
  }

  function undo() {
    // End sampling before restoring pixels; pointer-up must not replay the
    // unfinished stroke into the restored layer without a new history entry.
    if (state.drawing) _strokeTool.tryEnd();
    if (state.undoStack.length === 0) return;
    const target = state.undoStack.pop();
    const cur = _snapshotState();
    _shareSnapshotPixels(cur, target);
    cur._label = target._label || 'Edit';
    cur._ts = Date.now();
    state.redoStack.push(cur);
    _trimHistory(state.redoStack);
    _restoreState(target);
    _schedulePersist();
    _refreshHistoryPanelIfOpen();
  }

  function redo() {
    if (state.redoStack.length === 0) return;
    const target = state.redoStack.pop();
    const cur = _snapshotState();
    _shareSnapshotPixels(cur, target);
    cur._label = target._label || 'Edit';
    cur._ts = Date.now();
    state.undoStack.push(cur);
    _trimHistory(state.undoStack);
    _restoreState(target);
    _schedulePersist();
    _refreshHistoryPanelIfOpen();
  }

  // Jump to any state in the labeled history. Negative offsets go back
  // (into state.undoStack), positive go forward (into state.redoStack). 0 = current.
  // Used by the history panel.
  // History panel — full implementation in editor/history-panel.js.
  // Wrappers preserve the legacy names that the topbar History button
  // + undo/redo paths already reference.
  let _historySnapshotSeq = 0;

  // Take a named snapshot: an independent labelled copy of the document that
  // survives later edits (and undo-stack trimming) and can be restored later,
  // mirroring Photoshop's History-panel snapshots.
  function _takeHistorySnapshot(label) {
    const snap = _shareSnapshotPixels(_snapshotState(), state.undoStack.at(-1) || null);
    snap._label = label || ('Snapshot ' + (state.historySnapshots.length + 1));
    snap._ts = Date.now();
    snap._snapshotId = 'snap-' + (++_historySnapshotSeq);
    if (!Array.isArray(state.historySnapshots)) state.historySnapshots = [];
    state.historySnapshots.push(snap);
    while (state.historySnapshots.length > 20) state.historySnapshots.shift();
    _refreshHistoryPanelIfOpen();
    return { id: snap._snapshotId, label: snap._label, ts: snap._ts };
  }

  // Restore a named snapshot. The pre-restore state is pushed onto the undo
  // stack first, so a restore is itself undoable.
  function _restoreHistorySnapshot(id) {
    const snap = (state.historySnapshots || []).find(s => s._snapshotId === id);
    if (!snap) throw new Error('snapshot not found');
    try {
      const cur = _shareSnapshotPixels(_snapshotState(), state.undoStack.at(-1) || null);
      cur._label = 'Before snapshot: ' + (snap._label || 'Snapshot');
      cur._ts = Date.now();
      state.undoStack.push(cur);
      _trimHistory(state.undoStack);
      state.redoStack = [];
    } catch (e) { console.error('[gallery] snapshot restore push:', e); }
    _restoreState(snap);
    _schedulePersist();
    _refreshHistoryPanelIfOpen();
    return true;
  }

  function _deleteHistorySnapshot(id) {
    state.historySnapshots = (state.historySnapshots || []).filter(s => s._snapshotId !== id);
    _refreshHistoryPanelIfOpen();
    return true;
  }

  function _listHistorySnapshots() {
    return (state.historySnapshots || []).map(s => ({ id: s._snapshotId, label: s._label, ts: s._ts }));
  }

  const _historyPanel = createHistoryPanel({
    undo,
    redo,
    takeSnapshot: (label) => _takeHistorySnapshot(label),
    restoreSnapshot: (id) => _restoreHistorySnapshot(id),
    deleteSnapshot: (id) => _deleteHistorySnapshot(id),
    listSnapshots: () => _listHistorySnapshots(),
  });
  const _toggleHistoryPanel        = _historyPanel.toggleHistoryPanel;
  const _refreshHistoryPanelIfOpen = _historyPanel.refreshHistoryPanelIfOpen;

  return {
    snapshotState: _snapshotState,
    saveState: _saveState,
    restoreState: _restoreState,
    undo,
    redo,
    takeHistorySnapshot: _takeHistorySnapshot,
    restoreHistorySnapshot: _restoreHistorySnapshot,
    deleteHistorySnapshot: _deleteHistorySnapshot,
    listHistorySnapshots: _listHistorySnapshots,
    toggleHistoryPanel: _toggleHistoryPanel,
    refreshHistoryPanelIfOpen: _refreshHistoryPanelIfOpen,
  };
}
