/**
 * Draft and project restore for the image editor: the read side of the
 * project format. Rebuilds `state.layers`, groups, masks and saved
 * selections from a saved draft or project file, collects decode failures
 * into recovery warnings, and shows them as a toast. The write side lives
 * in draft-persistence.js.
 *
 * Reads and writes the shared `state` store directly. The factory takes
 * what still lives in galleryEditor.js: `createLayer`, `_getActiveMaskLayer`,
 * two callbacks for the precision guides and the saved selections menu
 * (both are created later by _buildEditor), and the `ui.js` module instance
 * used for toasts, passed in so this module does not import ui.js under a
 * second cache-busting URL.
 *
 * @param {{
 *   createLayer: (name: string, width: number, height: number) => object,
 *   _getActiveMaskLayer: () => object | null,
 *   _syncPrecisionGuides: () => void,
 *   _renderSavedSelectionsMenu: () => void,
 *   uiModule: { showToast: (message: string, ms?: number) => void } | null,
 * }} deps
 */
import { normalizeBlendIf as _normalizeBlendIf } from './blend-if.js';
import { state } from './state.js';
import {
  cloneDocumentValue as _cloneDocumentValue,
  nextLayerIdFromDocument as _nextLayerIdFromDocument,
  normalizeEditorView as _normalizeEditorView,
  prepareEditorDocument as _prepareEditorDocument,
} from './document-codec.js';
import { normalizeEffect as _normalizeEffect } from './effects.js';
import { normalizeAdjustmentData as _normalizeAdjustmentData } from './adjustment-layer.js';
import { normalizeTextData as _normalizeTextData, renderTextLayer as _renderTextLayer } from './text-layer.js';
import { normalizeShapeData as _normalizeShapeData, renderShapeLayer as _renderShapeLayer } from './shape-layer.js';
import { renderPlacedLayer as _renderPlacedLayer } from './placed-layer.js';
import {
  applyStoredAutoSelectPrefs as _applyStoredAutoSelectPrefs,
  syncOptionsBar as _syncOptionsBar,
} from './build/options-bar.js?v=20261231release104';
import {
  normalizeLayerLocks as _normalizeLayerLocks,
  normalizeLayerGroups as _normalizeLayerGroups,
} from './layer-groups.js';
import { normalizeLayerClipping as _normalizeLayerClipping } from './layer-clipping.js';

export function createDraftRestore({
  createLayer,
  _getActiveMaskLayer,
  _syncPrecisionGuides,
  _renderSavedSelectionsMenu,
  uiModule,
}) {
  // Hydrate state.layers from a previously-persisted draft. Accepts either the
  // raw payload (v1 localStorage shape) or a server response with
  // {payload: {...}}. Returns a promise that resolves once every layer's
  // dataURL has decoded into its canvas.
  async function _restoreDraft(draft) {
    // Server response: {id, name, payload:{...}, ...}. Unwrap.
    const rawData = draft.payload && typeof draft.payload === 'object' ? draft.payload : draft;
    const prepared = _prepareEditorDocument(rawData);
    const data = prepared.document;
    const restoreWarnings = [...prepared.warnings];
    const records = Array.isArray(data.layers) ? data.layers : [];
    _initCanvasFromDims(data.imgWidth, data.imgHeight);
    state.colorMode = data.colorMode === 'grayscale' ? 'grayscale' : 'rgb';
    state.bitDepth = 8;
    state.layers = [];
    state.layerOffsets.clear();
    Object.assign(state, _normalizeEditorView(data.view, {
      rulersVisible: state.rulersVisible,
      gridVisible: state.gridVisible,
      gridSize: state.gridSize,
      snapEnabled: state.snapEnabled,
      snapToGrid: state.snapToGrid,
      autoSelectLayer: state.autoSelectLayer,
      autoSelectTarget: state.autoSelectTarget,
      guides: { vertical: [], horizontal: [] },
    }));
    // Auto-select is a workspace preference: a draft's saved view must not
    // switch it back off behind the user's back, and the options-bar mirror
    // has to catch up after the restore.
    _applyStoredAutoSelectPrefs();
    {
      const optionsBar = document.getElementById('ge-options-bar');
      if (optionsBar) _syncOptionsBar(optionsBar);
    }

    const decodeInto = (dataUrl, canvas, ctx, failure) => new Promise(resolve => {
      if (!dataUrl) { resolve(null); return; }
      const img = new Image();
      img.onload = () => {
        try {
          if (!state.editorOpen) { resolve(null); return; }
          ctx.clearRect(0, 0, canvas.width, canvas.height);
          ctx.drawImage(img, 0, 0);
          resolve(null);
        } catch {
          resolve(failure);
        }
      };
      img.onerror = () => resolve(failure);
      img.src = dataUrl;
    });

    const decodes = [];
    const missingPlacedPreviewIds = new Set();
    for (const s of records) {
      const layer = createLayer(s.name || 'Layer', s.canvasW || state.imgWidth, s.canvasH || state.imgHeight);
      const generatedId = layer.id;
      layer.id = s.id || generatedId;
      if (generatedId !== layer.id) state.layerOffsets.delete(generatedId);
      layer.visible = s.visible !== false;
      layer.opacity = typeof s.opacity === 'number' ? s.opacity : 1;
      layer.locked = !!s.locked;
      layer.locks = _normalizeLayerLocks(s.locks);
      layer.clipped = !!s.clipped;
      layer.isBase = !!s.isBase;
      layer.blendMode = s.blendMode || 'source-over';
      layer.blendIf = _normalizeBlendIf(s.blendIf);
      layer.kind = s.kind || 'raster';
      layer.text = layer.kind === 'text' ? _normalizeTextData(s.text) : null;
      layer.shape = layer.kind === 'shape' ? _normalizeShapeData(s.shape) : null;
      layer.adjustment = layer.kind === 'adjustment' ? _normalizeAdjustmentData(s.adjustment) : null;
      layer.effects = Array.isArray(s.effects) ? s.effects.map(effect => {
        const normalized = _normalizeEffect(effect);
        const savedMask = effect?.mask;
        if (!savedMask?.imageData) return normalized;
        const canvas = document.createElement('canvas');
        canvas.width = savedMask.canvasW || layer.canvas.width;
        canvas.height = savedMask.canvasH || layer.canvas.height;
        const ctx = canvas.getContext('2d');
        try { ctx.putImageData(savedMask.imageData, 0, 0); } catch {}
        normalized.mask = {
          id: savedMask.id || `effect-mask-${state.nextLayerId++}`,
          name: savedMask.name || 'Effect Mask',
          visible: savedMask.visible !== false,
          canvas,
          ctx,
          canvasW: canvas.width,
          canvasH: canvas.height,
        };
        return normalized;
      }) : [];
      for (const effect of layer.effects) {
        const savedMask = effect.mask;
        if (!savedMask?.dataUrl || savedMask.canvas) continue;
        const canvas = document.createElement('canvas');
        canvas.width = savedMask.canvasW || layer.canvas.width;
        canvas.height = savedMask.canvasH || layer.canvas.height;
        const ctx = canvas.getContext('2d');
        effect.mask = {
          id: savedMask.id || `effect-mask-${state.nextLayerId++}`,
          name: savedMask.name || 'Effect Mask',
          visible: savedMask.visible !== false,
          canvas,
          ctx,
          canvasW: canvas.width,
          canvasH: canvas.height,
        };
        decodes.push(decodeInto(savedMask.dataUrl, canvas, ctx, {
          type: 'effect-mask', layerId: layer.id, id: effect.mask.id,
          message: `${layer.name} / ${effect.name || 'Effect'} mask was skipped because its image could not be decoded.`,
        }));
      }
      layer.placed = null;
      if (layer.kind === 'placed' && s.placed) {
        const sourceCanvas = document.createElement('canvas');
        sourceCanvas.width = s.placed.sourceWidth;
        sourceCanvas.height = s.placed.sourceHeight;
        layer.placed = {
          sourceCanvas,
          sourceWidth: s.placed.sourceWidth,
          sourceHeight: s.placed.sourceHeight,
          sourceName: s.placed.sourceName || 'Placed image',
          matrix: [...s.placed.matrix],
        };
        decodes.push(decodeInto(
          s.placed.sourceDataUrl,
          sourceCanvas,
          sourceCanvas.getContext('2d'),
          {
            type: 'placed-source', id: layer.id,
            message: `${layer.name} had a corrupt placed source and was recovered from its preview.`,
          },
        ));
      }
      layer.adjustments = _cloneDocumentValue(s.adjustments, layer.adjustments);
      layer.adjLayers = _cloneDocumentValue(s.adjLayers, []);
      layer.masks = [];
      for (const ms of Array.isArray(s.masks) ? s.masks : []) {
        const canvas = document.createElement('canvas');
        canvas.width = ms.canvasW || state.imgWidth;
        canvas.height = ms.canvasH || state.imgHeight;
        const ctx = canvas.getContext('2d');
        const mask = {
          id: ms.id || `mask-${state.nextLayerId++}`,
          name: ms.name || 'Mask',
          visible: ms.visible !== false,
          mode: ms.mode || 'selection',
          space: ms.space || (ms.mode === 'layer' ? 'layer' : 'document'),
          linked: ms.mode === 'layer' ? ms.linked !== false : true,
          offset: { x: Number(ms.offset?.x) || 0, y: Number(ms.offset?.y) || 0 },
          canvas,
          ctx,
        };
        layer.masks.push(mask);
        decodes.push(decodeInto(ms.dataUrl, canvas, ctx, {
          type: 'mask', layerId: layer.id, id: mask.id,
          message: `${layer.name} / ${mask.name} was skipped because its image could not be decoded.`,
        }));
      }
      layer.activeMaskId = s.activeMaskId && layer.masks.some(m => m.id === s.activeMaskId)
        ? s.activeMaskId
        : null;
      state.layers.push(layer);
      state.layerOffsets.set(layer.id, { ...(s.offset || { x: 0, y: 0 }) });
      if (layer.kind === 'placed' && !s.dataUrl) missingPlacedPreviewIds.add(layer.id);
      decodes.push(decodeInto(s.dataUrl, layer.canvas, layer.ctx, {
        type: ['text', 'shape'].includes(layer.kind) ? `${layer.kind}-preview` : (layer.kind === 'placed' ? 'placed-preview' : 'layer'), id: layer.id,
        message: ['text', 'shape'].includes(layer.kind)
          ? `${layer.name} preview was rebuilt from its editable ${layer.kind} data.`
          : `${layer.name} was skipped because its image could not be decoded.`,
      }));
    }

    const restoredGroups = (data.groups || []).map(source => {
      const group = {
        ...source,
        effects: Array.isArray(source.effects) ? source.effects.map(effect => _normalizeEffect(effect)) : [],
        masks: [],
      };
      for (const savedMask of source.masks || []) {
        const canvas = document.createElement('canvas');
        canvas.width = savedMask.canvasW || state.imgWidth;
        canvas.height = savedMask.canvasH || state.imgHeight;
        const ctx = canvas.getContext('2d');
        const mask = {
          id: savedMask.id || `mask-${state.nextLayerId++}`,
          name: savedMask.name || 'Group Mask',
          visible: savedMask.visible !== false,
          mode: 'group',
          space: 'document',
          canvas,
          ctx,
        };
        group.masks.push(mask);
        decodes.push(decodeInto(savedMask.dataUrl, canvas, ctx, {
          type: 'group-mask', groupId: group.id, id: mask.id,
          message: `${group.name} / ${mask.name} was skipped because its image could not be decoded.`,
        }));
      }
      group.activeMaskId = group.masks.some(mask => mask.id === source.activeMaskId) ? source.activeMaskId : null;
      return group;
    });

    state.savedSelections = (data.savedSelections || []).map(source => {
      const canvas = document.createElement('canvas');
      canvas.width = source.canvasW || state.imgWidth;
      canvas.height = source.canvasH || state.imgHeight;
      const selection = { id: source.id, name: source.name || 'Selection', canvas };
      decodes.push(decodeInto(source.dataUrl, canvas, canvas.getContext('2d'), {
        type: 'saved-selection', id: source.id,
        message: `${selection.name} was skipped because its saved selection could not be decoded.`,
      }));
      return selection;
    });
    state.lastSelection = null;
    state.nextSavedSelectionId = Math.max(1, ...state.savedSelections.map(selection => {
      const match = String(selection.id || '').match(/(\d+)$/);
      return match ? Number(match[1]) + 1 : 1;
    }));

    const decodeFailures = (await Promise.all(decodes)).filter(Boolean);
    const failedLayerIds = new Set(decodeFailures.filter(item => item.type === 'layer').map(item => item.id));
    const failedPlacedSourceIds = new Set(decodeFailures.filter(item => item.type === 'placed-source').map(item => item.id));
    const failedPlacedPreviewIds = new Set(decodeFailures.filter(item => item.type === 'placed-preview').map(item => item.id));
    for (const layer of state.layers) {
      if (layer.kind !== 'placed') continue;
      if (failedPlacedSourceIds.has(layer.id)) {
        layer.kind = 'raster';
        layer.placed = null;
        if (failedPlacedPreviewIds.has(layer.id) || missingPlacedPreviewIds.has(layer.id)) failedLayerIds.add(layer.id);
        continue;
      }
      // The serialized layer canvas is the exact visible result at save time.
      // Do not redraw it from the immutable source during restore: another
      // interpolation pass can change pixels across browsers. Rebuild only
      // when an older/incomplete project has no rendered preview.
      if (!missingPlacedPreviewIds.has(layer.id)) continue;
      const rendered = _renderPlacedLayer(layer);
      if (rendered) state.layerOffsets.set(layer.id, rendered.offset);
    }
    const failedMaskIds = new Set(decodeFailures.filter(item => item.type === 'mask').map(item => item.id));
    if (failedLayerIds.size) {
      state.layers = state.layers.filter(layer => {
        if (!failedLayerIds.has(layer.id)) return true;
        state.layerOffsets.delete(layer.id);
        return false;
      });
    }
    for (const layer of state.layers) {
      if (failedMaskIds.size) layer.masks = (layer.masks || []).filter(mask => !failedMaskIds.has(mask.id));
      if (!layer.masks.some(mask => mask.id === layer.activeMaskId)) layer.activeMaskId = null;
    }
    const failedGroupMaskIds = new Set(decodeFailures.filter(item => item.type === 'group-mask').map(item => item.id));
    for (const group of restoredGroups) {
      if (failedGroupMaskIds.size) group.masks = group.masks.filter(mask => !failedGroupMaskIds.has(mask.id));
      if (!group.masks.some(mask => mask.id === group.activeMaskId)) group.activeMaskId = null;
    }
    const failedSelectionIds = new Set(decodeFailures.filter(item => item.type === 'saved-selection').map(item => item.id));
    if (failedSelectionIds.size) {
      state.savedSelections = state.savedSelections.filter(selection => !failedSelectionIds.has(selection.id));
    }
    restoreWarnings.push(...decodeFailures.map(item => item.message));
    if (!state.layers.length) throw new Error('No recoverable layers could be decoded from this project.');

    state.nextLayerId = _nextLayerIdFromDocument(data);
    state.activeLayerId = data.activeLayerId && state.layers.some(l => l.id === data.activeLayerId)
      ? data.activeLayerId
      : state.layers[state.layers.length - 1].id;
    state.layerGroups = restoredGroups;
    state.activeGroupId = null;
    state.selectedLayerIds = [state.activeLayerId];
    state.selectionAnchorId = state.activeLayerId;
    _normalizeLayerGroups(state);
    _normalizeLayerClipping(state);
    const activeMask = _getActiveMaskLayer();
    state.maskCanvas = activeMask?.canvas || null;
    state.maskCtx = activeMask?.ctx || null;
    for (const layer of state.layers) {
      if (layer.kind === 'text' && layer.text) _renderTextLayer(layer);
      if (layer.kind === 'shape' && layer.shape) _renderShapeLayer(layer);
    }
    _syncPrecisionGuides();
    _renderSavedSelectionsMenu?.();
    return { warnings: restoreWarnings, migratedFrom: prepared.migratedFrom };
  }

  function _showDocumentRestoreReport(report) {
    const warnings = Array.isArray(report?.warnings) ? report.warnings.filter(Boolean) : [];
    if (!warnings.length || !uiModule) return;
    const preview = warnings.slice(0, 2).join(' ');
    const remaining = warnings.length > 2 ? ` (+${warnings.length - 2} more)` : '';
    uiModule.showToast(`Opened with ${warnings.length} recovery warning${warnings.length === 1 ? '' : 's'}: ${preview}${remaining}`, 9000);
  }

  // Used both by the fresh openEditor path and by _restoreDraft. The full
  // _initCanvas in openEditor is closure-scoped, so factored out here.
  function _initCanvasFromDims(w, h) {
    state.imgWidth = w;
    state.imgHeight = h;
    if (state.mainCanvas) {
      state.mainCanvas.width = w;
      state.mainCanvas.height = h;
    }
    state.maskCanvas = document.createElement('canvas');
    state.maskCanvas.width = w;
    state.maskCanvas.height = h;
    state.maskCtx = state.maskCanvas.getContext('2d');
  }

  return {
    restoreDraft: _restoreDraft,
    showDocumentRestoreReport: _showDocumentRestoreReport,
  };
}
