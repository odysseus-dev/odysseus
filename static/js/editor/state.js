/**
 * Editor state store — a single mutable object that the gallery editor
 * and its tool modules read and write directly.
 *
 * Migration: galleryEditor.js used to own ~110 module-scope `let`
 * declarations and capture them via closure. Tool modules can't import
 * a `let` binding's mutations across module boundaries, so we move the
 * state into a single exported OBJECT whose properties are freely
 * mutated by anyone holding a reference. Read/write `state.transformW`
 * exactly the way the old code wrote `_transformW`.
 *
 * Slices land here one tool at a time; this file grows as more state
 * migrates out of galleryEditor.js. Defaults match the legacy
 * module-scope initializers verbatim — every `state.foo = …` reset
 * site in galleryEditor.js still works unchanged.
 */
export const state = {
  // ── Transform tool ──
  // Drag-resize / rotate session state. While `transformActive` is
  // false every field below should be considered stale.
  transformActive: false,
  transformTarget: null,
  transformLayer: null,
  transformOrigW: 0,
  transformOrigH: 0,
  transformSessionStartW: 0,
  transformSessionStartH: 0,
  // Which corner/edge handle the user is currently dragging. One of
  // 'tl' | 't' | 'tr' | 'r' | 'br' | 'b' | 'bl' | 'l' | 'rot' | null.
  transformHandle: null,
  // Which handle is currently under the cursor (no drag). Drives the
  // hover cursor lookup; lives next to `transformHandle` because both
  // come from `_getTransformHandle`.
  hoveredHandle: null,
  // Snapshot of the layer canvas + offset at transform start so Cancel
  // can restore exactly without re-fetching from the layer.
  transformOrigCanvas: null,
  transformOrigMasks: [],
  transformOrigOffset: null,
  transformSelectionCanvas: null,
  transformLayers: [],
  transformItems: [],
  transformSelectionBounds: null,
  transformBounds: null,
  transformCenter: null,
  transformStartCenter: null,
  // In-progress dimensions / rotation / flips committed on Apply.
  transformPendingW: 0,
  transformPendingH: 0,
  transformPendingRot: 0,
  transformPendingFlipH: false,
  transformPendingFlipV: false,
  transformPendingSkewX: 0,
  transformPendingSkewY: 0,
  transformPendingPerspX: 0,
  transformPendingPerspY: 0,
  // Free distort (Ctrl/Cmd+drag a handle): per-corner offsets in frame-normal
  // units (each component is a fraction of the frame width/height; ±0.5 is
  // the frame half-size). null when no handle has been distorted.
  transformPendingDistort: null,
  transformAspectLock: true,
  // Keep raster transforms source-backed unless the user explicitly opts out
  // in the Transform popup.
  transformPreserveSource: true,
  // Floating Transform popup element + drag-start offsets.
  transformPopup: null,
  transformStartX: 0,
  transformStartY: 0,
  transformStartRotation: 0,
  transformStartFlipH: false,
  transformStartFlipV: false,
  transformStartOffX: 0,
  transformStartOffY: 0,
  // Transform overlay canvas — separate canvas positioned over the
  // main canvas with extra slack for handle rendering. Created by
  // _buildEditor; the move/transform tools draw their handle layer
  // onto its 2D context.
  transformOverlay: null,
  transformOverlayCtx: null,

  // ── Magic Wand tool ──
  // Binary selection mask + the layer it was sampled from. `wandMask`
  // is a canvas the size of `wandLayer`'s pixels, white where selected,
  // transparent elsewhere. `wandLastSeed` remembers the last click so
  // tolerance retunes can re-run the flood-fill without re-prompting.
  wandMask: null,
  wandLayerId: null,
  wandMaskSpace: 'layer',
  selectionSource: null,
  wandTolerance: 24,
  wandMaskVisible: true,
  wandMode: 'replace',
  wandLiveRetune: false,
  wandLastSeed: null,
  // Quick Selection brush size (px) and Color Range fuzziness (0-200).
  quickSelectBrushSize: 24,
  colorRangeFuzz: 40,
  // Cached layer pixel data (getImageData is O(pixels) — expensive for
  // 4K layers; invalidated when the active layer changes).
  wandSrcCache: null,

  // ── Brush / Eraser / Clone tools ──
  // Shared paint color (brush picks up the swatch; eraser and clone
  // ignore color but reuse the same picker control).
  color: '#e06c75',
  // Brush diameter in canvas pixels. Persisted across tool switches;
  // bumped to a mask-friendly default on first inpaint entry.
  brushSize: 8,
  // Per-tool stroke modifiers — opacity + flow + softness. Each tool
  // owns its own row so users can dial them in independently.
  brushOpacity: 100,
  brushFlow: 100,
  brushSoftness: 100,
  smudgeStrength: 65,
  dodgeBurnIntensity: 25,
  // Liquify warp brush — mode plus the dab radius (image px) and strength.
  liquifyMode: 'push',
  liquifySize: 120,
  liquifyStrength: 50,
  eraserOpacity: 100,
  eraserFlow: 100,
  eraserSoftness: 100,
  cloneOpacity: 100,
  cloneFlow: 100,
  cloneSoftness: 100,
  brushSpacing: 15,
  brushSmoothing: 25,
  brushBlendMode: 'source-over',
  // Pixel brush: when true, the Brush/Eraser stamp crisp 1px hard pixels
  // (integer fillRect + Bresenham line, no anti-aliasing) instead of a
  // soft/feathered circle. Set by the "Pixel 1px" brush preset.
  brushPixel: false,
  // Paint Bucket: colour tolerance (0-255) for the flood fill. 0 fills only
  // exactly-matching pixels; higher values spill across anti-aliased edges.
  bucketTolerance: 32,
  // Mirrored painting: off | vertical | horizontal | both | radial.
  paintSymmetry: 'off',
  symmetrySegments: 6,
  historyBrushSource: null,
  layerFilter: { query: '', kind: 'all' },
  gradientStart: '#e06c75',
  gradientMid: '#808080',
  gradientMidPosition: 50,
  gradientMidEnabled: false,
  gradientEnd: '#ffffff',
  gradientEndAlpha: 100,
  gradientOpacity: 100,
  gradientType: 'linear-gradient',
  gradientStops: [],
  gradientActive: false,
  // Flattened visual baseline for the non-destructive BEFORE compare view.
  compareBaselineCanvas: null,
  compareActive: false,
  pressureSize: true,
  pressureOpacity: false,
  pressureFlow: true,
  eyedropperSample: 'composite',
  // Photoshop eyedropper "Sample Size": 1 = Point Sample, 3/5/11/31/51 =
  // N-by-N average. Anything > 1 averages a square block under the cursor.
  eyedropperSampleSize: 1,
  // Clone-stamp source point (set via Alt-click or double-tap). Null
  // means no source picked yet — clicking with the clone tool no-ops
  // until a source is set.
  cloneSourceX: null,
  cloneSourceY: null,
  // Stroke-start offsets so the source moves WITH the brush, keeping
  // the source→destination offset constant across the stroke.
  cloneStrokeStartX: null,
  cloneStrokeStartY: null,
  // Frozen snapshot of the source layer's pixels at stroke start so
  // moving the source over previously-painted pixels samples the
  // original, not the in-progress stamp ring.
  cloneSourceSnapshot: null,
  cloneSourceLayerId: null,
  // Patch tool — live drag offset (pixels) from the selection to the
  // source region; applied on pointer-up.
  patchDx: 0,
  patchDy: 0,
  // Where Clone / Healing reads pixels from. Keep the existing active-layer
  // behavior as the default; composite sampling is useful for retouching a
  // visible result while painting on a separate layer.
  cloneSampleMode: 'active-layer',
  cloneSourceOffsetX: 0,
  cloneSourceOffsetY: 0,
  // Mobile: double-tap detection for "set source" since Alt-click
  // isn't an option without a keyboard.
  cloneLastTapTime: 0,
  cloneLastTapX: 0,
  cloneLastTapY: 0,

  // ── Inpaint + mask ──
  // Active mask canvas + its 2D context. Re-pointed to the active
  // mask sub-layer whenever the user picks a different mask in the
  // layer panel.
  maskCanvas: null,
  maskCtx: null,
  maskVisible: true,
  // Show the active mask as a standalone black/white document preview.
  maskInspectMode: false,
  // Reused canvas for the union-of-masks tint pass (saves repeated
  // allocation on every composite).
  compositeMaskUnion: null,
  // Visual tint applied to mask pixels in the composite — purely
  // cosmetic; the AI model still sees a hard binary mask.
  maskTintColor: 'rgba(255, 110, 110, 1)',
  maskTintOpacity: 0.28,
  // Inpaint-tool paint vs erase modes (Ctrl+Alt flips for a single
  // stroke; UI buttons toggle the persistent setting).
  inpaintEraseMode: false,
  inpaintEraseStroke: false,
  // First-entry guard: bump brush size to the mask-friendly default
  // the first time the user opens inpaint per session.
  inpaintBrushInitialised: false,
  // Last successful inpaint result layer — drives the live edge
  // feather / stroke sliders (those only apply to the most recent
  // result).
  lastInpaintLayerId: null,
  // Captured handlers so we can detach them on close without leaking.
  inpaintDismissHandlers: null,
  // Background-remove tool state — pristine snapshot so the edge
  // cleanup sliders can live-rebuild alpha without re-running rembg.
  rembgLiveLayer: null,
  rembgLiveSnap: null,
  // Memoised "is rembg installed on the server?" probe.
  rembgInstalledCache: null,

  // ── Stroke drag state ──
  // Generic in-progress-stroke flags shared by brush/eraser/clone/
  // inpaint. `lastX/Y` are the last mouse position used to interpolate
  // a continuous line through fast-moving cursor samples.
  drawing: false,
  lastX: 0,
  lastY: 0,

  // ── Move tool ──
  moving: false,
  moveStartX: 0,
  moveStartY: 0,
  // Layer offset at drag start so we can compute the new offset by
  // (mouse - startMouse) + startOffset rather than accumulating delta.
  moveLayerOffsetX: 0,
  moveLayerOffsetY: 0,
  moveLayerOffsets: new Map(),
  movePlacedSources: new Map(),
  moveMaskTarget: null,
  moveMaskOffsetX: 0,
  moveMaskOffsetY: 0,
  moveUnlinkedMaskOffsets: new Map(),
  // Becomes true after the first real position change in a drag. A plain
  // click must not create an empty undo step or clear the redo stack.
  moveHistorySaved: false,
  // Snap guides drawn during a move-tool drag (Ctrl held). Each entry
  // is a vertical / horizontal line in canvas space.
  activeSnapGuides: null,

  // ── Crop tool ──
  cropping: false,
  cropStart: null,
  cropEnd: null,
  cropRect: null,
  cropAspectLock: null,
  // Chosen crop aspect preset ('free' | 'original' | 'W:H'). Locks new crop
  // drags to the ratio and is applied to an existing crop rect.
  cropAspectPreset: 'free',
  // True while the user drags the inside of an already-finished crop
  // rect to reposition it.
  cropMoving: false,
  cropMoveStart: null,

  // ── Lasso tool ──
  // Freehand selection polygon in canvas pixels. Empty when no lasso
  // is in progress or staged.
  lassoPoints: [],
  lassoActive: false,
  // Magnetic lasso sub-mode: snap dragged points to the strongest
  // local luminance gradient within `lassoMagneticWidth` px when the
  // edge exceeds `lassoMagneticContrast` (0-100).
  lassoMagnetic: false,
  lassoMagneticWidth: 12,
  lassoMagneticContrast: 20,

  // ── Marquee selection ──
  marqueeShape: 'rectangle',
  marqueeConstraint: 'free',
  marqueeRatioWidth: 1,
  marqueeRatioHeight: 1,
  marqueeFixedWidth: 100,
  marqueeFixedHeight: 100,
  marqueeActive: false,
  marqueeStart: null,
  marqueeRect: null,
  selectionMoving: false,
  selectionMoveStart: null,
  selectionMoveOrigin: null,
  quickMaskActive: false,
  selectionOverlay: null,
  selectionOverlayCtx: null,
  savedSelections: [],
  lastSelection: null,
  nextSavedSelectionId: 1,

  // In-editor copy/paste — separate from the OS clipboard so we can
  // round-trip layer alpha and metadata losslessly.
  internalClipboard: null,

  // ── Editor DOM refs ──
  // Root container that openEditor mounts into.
  container: null,
  // Main image canvas + its 2D context. Re-created on every openEditor
  // so the editor can reopen with fresh dimensions.
  mainCanvas: null,
  mainCtx: null,
  // Transparent document composite. The checkerboard is drawn separately on
  // mainCanvas so blend modes match flattened export instead of blending with UI.
  documentCompositeCanvas: null,
  // True only when documentCompositeCanvas matches the latest render
  // generation. Autosave thumbnails may reuse it; async renders clear it
  // before starting and set it again only after committing the frame.
  documentRenderReady: false,
  groupCompositeCanvas: null,
  groupCompositeCanvases: new Map(),
  clippingCompositeCanvas: null,

  // ── Document + layers ──
  layers: [],
  activeLayerId: null,
  selectedLayerIds: [],
  selectionAnchorId: null,
  layerGroups: [],
  activeGroupId: null,
  // Active tool ID — one of move/crop/transform/brush/eraser/clone/
  // lasso/wand/inpaint/rembg/harmonize/sharpen/upscale/style.
  tool: 'move',
  // Display zoom (1 = 100%). pan{X,Y} translate the canvas inside the
  // viewport.
  zoom: 1,
  panX: 0,
  panY: 0,
  // Degrees the view is turned. The picture itself stays as it is.
  viewAngle: 0,
  spacePanActive: false,
  navigationPanning: false,
  rulersVisible: true,
  gridVisible: false,
  gridSize: 16,
  snapEnabled: false,
  snapToGrid: false,
  // Move-tool auto-select: OFF by default (Photoshop parity). When on, a
  // Move-tool mousedown picks the topmost visible unlocked layer (or its
  // group) under the pointer; Ctrl/Cmd+mousedown does it temporarily.
  autoSelectLayer: false,
  autoSelectTarget: 'layer',
  guides: { vertical: [], horizontal: [] },
  // Document dimensions in canvas pixels.
  imgWidth: 0,
  imgHeight: 0,
  // Document color mode and bit depth (metadata; canvas is RGBA8).
  colorMode: 'rgb',
  bitDepth: 8,
  // Gallery image id this editor session is editing, or null for
  // blank-canvas drafts.
  imageId: null,
  // Original file extension so save-over-original re-encodes in the
  // same format (JPEG vs PNG matters: JPEG cuts upload size 5-10× for
  // camera photos over remote tunnels).
  originalExt: 'png',
  // True between openEditor / closeEditor — guards async callbacks
  // that fire after the user closes the editor (don't draw onto a
  // dead canvas, don't re-mount the spinner).
  editorOpen: false,
  // Changes whenever a new editor document owns the shared persistence lane.
  editorSessionToken: 0,
  // Document-level click-away handlers registered for the current
  // session. Tracked so closeEditor can detach them all cleanly.
  // Mutated in place (push / length = 0); the reference never changes.
  editorDocClickHandlers: [],

  // ── Undo / redo ──
  undoStack: [],
  redoStack: [],

  // ── Layer offsets + id allocation ──
  // Map<layerId, {x, y}> — kept in a Map so we can serialise it
  // separately from the layer's own canvas. Mutated in place.
  layerOffsets: new Map(),
  nextLayerId: 1,

  // ── Popup / panel handles ──
  fxPopupEl: null,
  fxPopupLayerId: null,
  fxMenuEl: null,
  adjPopupEl: null,
  // rAF-throttled live preview while sliders are dragged in adj popups.
  adjRafPending: false,
  // Layer whose staged adjustment owns the queued preview frame. Clearing
  // this invalidates a frame when the popup closes or changes layers.
  adjPreviewLayer: null,
  historyPanelEl: null,
  // Named snapshots (Photoshop-style restore points). Each entry is an
  // independent value snapshot { _snapshotId, _label, _ts, ... } that
  // survives later edits and undo-stack trimming.
  historySnapshots: [],
  // Custom brush-cursor overlay element (circle following the mouse).
  cursorEl: null,
  // Hover-preview thumbnail floating element (singleton, repositioned).
  layerThumbEl: null,
  // Loading-overlay element (whirlpool + label).
  editorLoadingEl: null,

  // ── Draft persistence & revision tracking ──
  draftId: null,
  draftName: '',
  documentId: null,
  documentRevision: 0,
  persistingRevision: 0,
  savedRevision: 0,
  persistRetryTimer: null,
  persistRetryCount: 0,
  persistTimer: null,
  // Current PUT/POST promise so concurrent saves can chain.
  persistInFlight: null,
  // True when an edit happened during an in-flight save — triggers a
  // follow-up persist after the current one finishes.
  persistDirty: false,
  // Last surfaced autosave failure; avoids repeating the same toast per edit.
  persistErrorMessage: null,
};
