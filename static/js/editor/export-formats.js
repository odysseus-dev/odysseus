/** Encoders for export formats the browser cannot write itself. */

const ascii = text => Uint8Array.from(text, c => c.charCodeAt(0));

function joinBytes(parts) {
  const out = new Uint8Array(parts.reduce((total, part) => total + part.length, 0));
  let offset = 0;
  for (const part of parts) { out.set(part, offset); offset += part.length; }
  return out;
}

/** 24-bit BMP. Rows run bottom to top and are padded to four bytes. */
export function encodeBmp({ data, width, height }) {
  const stride = (width * 3 + 3) & ~3;
  const bytes = new Uint8Array(54 + stride * height);
  const view = new DataView(bytes.buffer);
  bytes.set(ascii('BM'));
  view.setUint32(2, bytes.length, true);
  view.setUint32(10, 54, true);
  view.setUint32(14, 40, true);
  view.setInt32(18, width, true);
  view.setInt32(22, height, true);
  view.setUint16(26, 1, true);
  view.setUint16(28, 24, true);
  view.setUint32(34, stride * height, true);
  view.setInt32(38, 3780, true);
  view.setInt32(42, 3780, true);
  for (let y = 0; y < height; y++) {
    let to = 54 + (height - 1 - y) * stride;
    let from = y * width * 4;
    for (let x = 0; x < width; x++, from += 4) {
      bytes[to++] = data[from + 2];
      bytes[to++] = data[from + 1];
      bytes[to++] = data[from];
    }
  }
  return bytes;
}

/** Uncompressed 8-bit RGBA TIFF. */
export function encodeTiff({ data, width, height }) {
  const entries = 14;
  const extra = 8 + 2 + entries * 12 + 4;
  const pixels = extra + 24;
  const bytes = new Uint8Array(pixels + data.length);
  const view = new DataView(bytes.buffer);
  bytes.set(ascii('II'));
  view.setUint16(2, 42, true);
  view.setUint32(4, 8, true);
  view.setUint16(8, entries, true);
  let at = 10;
  const SHORT = 3, LONG = 4, RATIONAL = 5;
  const tag = (id, type, count, value) => {
    view.setUint16(at, id, true);
    view.setUint16(at + 2, type, true);
    view.setUint32(at + 4, count, true);
    if (type === SHORT && count === 1) view.setUint16(at + 8, value, true);
    else view.setUint32(at + 8, value, true);
    at += 12;
  };
  tag(256, LONG, 1, width);
  tag(257, LONG, 1, height);
  tag(258, SHORT, 4, extra);
  tag(259, SHORT, 1, 1);
  tag(262, SHORT, 1, 2);
  tag(273, LONG, 1, pixels);
  tag(274, SHORT, 1, 1);
  tag(277, SHORT, 1, 4);
  tag(278, LONG, 1, height);
  tag(279, LONG, 1, data.length);
  tag(282, RATIONAL, 1, extra + 8);
  tag(283, RATIONAL, 1, extra + 16);
  tag(296, SHORT, 1, 2);
  tag(338, SHORT, 1, 2);
  for (let i = 0; i < 4; i++) view.setUint16(extra + i * 2, 8, true);
  for (const offset of [8, 16]) {
    view.setUint32(extra + offset, 96, true);
    view.setUint32(extra + offset + 4, 1, true);
  }
  bytes.set(data, pixels);
  return bytes;
}

const colourKey = (r, g, b) => ((r >> 3) << 10) | ((g >> 3) << 5) | (b >> 3);

/** Median cut: split the widest group of colours until there are `limit`. */
function buildPalette(data, limit) {
  const count = new Uint32Array(32768);
  const sums = [0, 1, 2].map(() => new Float64Array(32768));
  for (let i = 0; i < data.length; i += 4) {
    if (data[i + 3] < 128) continue;
    const key = colourKey(data[i], data[i + 1], data[i + 2]);
    count[key]++;
    for (let c = 0; c < 3; c++) sums[c][key] += data[i + c];
  }
  const colours = [];
  for (let key = 0; key < 32768; key++) {
    if (count[key]) colours.push([sums[0][key] / count[key], sums[1][key] / count[key], sums[2][key] / count[key], count[key]]);
  }
  const measure = list => {
    let channel = 0, spread = -1, weight = 0;
    for (const colour of list) weight += colour[3];
    for (let c = 0; c < 3; c++) {
      let low = 255, high = 0;
      for (const colour of list) { low = Math.min(low, colour[c]); high = Math.max(high, colour[c]); }
      if (high - low > spread) { spread = high - low; channel = c; }
    }
    return { list, channel, weight, score: list.length > 1 ? spread * Math.sqrt(weight) : -1 };
  };
  const groups = [measure(colours)];
  while (groups.length < limit) {
    let widest = 0;
    for (let i = 1; i < groups.length; i++) if (groups[i].score > groups[widest].score) widest = i;
    const { list, channel, weight, score } = groups[widest];
    if (score < 0) break;
    list.sort((a, b) => a[channel] - b[channel]);
    let cut = 1, seen = list[0][3];
    while (cut < list.length - 1 && seen + list[cut][3] / 2 < weight / 2) seen += list[cut++][3];
    groups.splice(widest, 1, measure(list.slice(0, cut)), measure(list.slice(cut)));
  }
  return groups.filter(group => group.weight).map(({ list, weight }) =>
    [0, 1, 2].map(c => Math.round(list.reduce((total, colour) => total + colour[c] * colour[3], 0) / weight)));
}

/** Palette index per pixel, spreading the rounding error (Floyd-Steinberg). */
function ditherToPalette({ data, width, height }, palette, clear) {
  const indexes = new Uint8Array(width * height);
  const nearest = new Int16Array(32768).fill(-1);
  const find = (r, g, b) => {
    const key = colourKey(r, g, b);
    if (nearest[key] >= 0) return nearest[key];
    let best = 0, distance = Infinity;
    for (let i = 0; i < palette.length; i++) {
      const d = (palette[i][0] - r) ** 2 + (palette[i][1] - g) ** 2 + (palette[i][2] - b) ** 2;
      if (d < distance) { distance = d; best = i; }
    }
    return nearest[key] = best;
  };
  let row = new Float32Array((width + 2) * 3);
  let next = new Float32Array((width + 2) * 3);
  const value = [0, 0, 0];
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const at = y * width + x;
      if (data[at * 4 + 3] < 128) { indexes[at] = clear; continue; }
      const error = (x + 1) * 3;
      for (let c = 0; c < 3; c++) value[c] = Math.max(0, Math.min(255, Math.round(data[at * 4 + c] + row[error + c])));
      const index = find(value[0], value[1], value[2]);
      indexes[at] = index;
      for (let c = 0; c < 3; c++) {
        const off = value[c] - palette[index][c];
        row[error + 3 + c] += off * 7 / 16;
        next[error - 3 + c] += off * 3 / 16;
        next[error + c] += off * 5 / 16;
        next[error + 3 + c] += off / 16;
      }
    }
    [row, next] = [next, row];
    next.fill(0);
  }
  return indexes;
}

function lzw(indexes, minimum) {
  const clear = 1 << minimum;
  const out = [];
  let block = [], bits = 0, held = 0, size = minimum + 1, next = clear + 2;
  let table = new Map();
  const write = code => {
    held |= code << bits;
    bits += size;
    while (bits >= 8) {
      block.push(held & 255);
      held >>>= 8;
      bits -= 8;
      if (block.length === 255) { out.push(Uint8Array.of(255, ...block)); block = []; }
    }
  };
  write(clear);
  let prefix = indexes[0];
  for (let i = 1; i < indexes.length; i++) {
    const key = (prefix << 8) | indexes[i];
    const known = table.get(key);
    if (known !== undefined) { prefix = known; continue; }
    write(prefix);
    if (next < 4096) {
      if (next === 1 << size) size++;
      table.set(key, next++);
    } else {
      write(clear);
      table = new Map();
      size = minimum + 1;
      next = clear + 2;
    }
    prefix = indexes[i];
  }
  write(prefix);
  // The reader adds one more entry after that code and may widen with it.
  if (next === 1 << size && size < 12) size++;
  write(clear + 1);
  if (bits) block.push(held & 255);
  if (block.length) out.push(Uint8Array.of(block.length, ...block));
  out.push(Uint8Array.of(0));
  return joinBytes(out);
}

/** One-frame GIF with up to 255 colours and on/off transparency. */
export function encodeGif(image) {
  const { width, height } = image;
  const palette = buildPalette(image.data, 255);
  const clear = palette.length;
  const indexes = ditherToPalette(image, palette, clear);
  const depth = Math.max(2, Math.ceil(Math.log2(palette.length + 1)));
  const table = new Uint8Array(3 << depth);
  palette.forEach((colour, i) => table.set(colour, i * 3));
  const size = [width & 255, width >> 8, height & 255, height >> 8];
  return joinBytes([
    ascii('GIF89a'),
    Uint8Array.of(...size, 0xf0 | (depth - 1), 0, 0),
    table,
    Uint8Array.of(0x21, 0xf9, 4, 1, 0, 0, clear, 0),
    Uint8Array.of(0x2c, 0, 0, 0, 0, ...size, 0, depth),
    lzw(indexes, depth),
    Uint8Array.of(0x3b),
  ]);
}

/** One-page PDF around a JPEG, at 96 pixels to the inch. */
export function encodePdf(jpeg, width, height) {
  const points = value => Number((value * 0.75).toFixed(2));
  const [w, h] = [points(width), points(height)];
  const draw = `q ${w} 0 0 ${h} 0 0 cm /Image Do Q`;
  const objects = [
    ['<< /Type /Catalog /Pages 2 0 R >>'],
    ['<< /Type /Pages /Kids [3 0 R] /Count 1 >>'],
    [`<< /Type /Page /Parent 2 0 R /MediaBox [0 0 ${w} ${h}] /Resources << /XObject << /Image 4 0 R >> >> /Contents 5 0 R >>`],
    [`<< /Type /XObject /Subtype /Image /Width ${width} /Height ${height} /ColorSpace /DeviceRGB /BitsPerComponent 8 /Filter /DCTDecode /Length ${jpeg.length} >>\nstream\n`, jpeg, '\nendstream'],
    [`<< /Length ${draw.length} >>\nstream\n${draw}\nendstream`],
  ];
  const parts = [ascii('%PDF-1.4\n')];
  let length = parts[0].length;
  const add = part => {
    const bytes = typeof part === 'string' ? ascii(part) : part;
    parts.push(bytes);
    length += bytes.length;
  };
  const offsets = objects.map((object, i) => {
    const offset = length;
    add(`${i + 1} 0 obj\n`);
    object.forEach(add);
    add('\nendobj\n');
    return offset;
  });
  const start = length;
  add(`xref\n0 ${objects.length + 1}\n0000000000 65535 f \n${offsets.map(offset => `${String(offset).padStart(10, '0')} 00000 n \n`).join('')}`);
  add(`trailer\n<< /Size ${objects.length + 1} /Root 1 0 R >>\nstartxref\n${start}\n%%EOF\n`);
  return joinBytes(parts);
}
