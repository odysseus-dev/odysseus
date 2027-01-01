import test from 'node:test';
import assert from 'node:assert/strict';
import { modelCaps } from '../static/js/editor/ai-models.js';

test('Grok image models appear in both generation and edit lists', () => {
  for (const id of ['grok-2-image', 'grok-3-image', 'grok-imagine-image-2.0', 'xai/grok-imagine']) {
    assert.deepEqual(modelCaps(id, '', 'image'), { gen: true, inpaint: true }, id);
  }
});

test('recognized image-generation fallbacks are editable', () => {
  for (const id of ['imagen-4', 'ideogram-3', 'recraft-v3', 'midjourney-v6', 'seedream-3']) {
    assert.deepEqual(modelCaps(id, '', ''), { gen: true, inpaint: true }, id);
  }
});

test('DALL-E 3 remains generation-only', () => {
  assert.deepEqual(modelCaps('dall-e-3', '', 'image'), { gen: true, inpaint: false });
});

test('vision-only and text models stay out of the image edit list', () => {
  for (const id of ['qwen2.5-vl', 'gpt-4o', 'clip-vit-large', 'llava-next']) {
    assert.equal(modelCaps(id, '', '').inpaint, false, id);
  }
});
