export function barPercent(line) {
  // Hugging Face prints a bar without a number: "Downloading bytes: ███▌     | 2.73GB, 6.31MB/s".
  const bar = String(line || '').match(/:\s?([█▉▊▋▌▍▎▏ ]+)\|/)?.[1];
  if (!bar || !bar.trim()) return null;
  const filled = [...bar].reduce((sum, c) => sum + (c === ' ' ? 0 : (8 - '█▉▊▋▌▍▎▏'.indexOf(c)) / 8), 0);
  return Math.min(100, Math.floor(filled / bar.length * 100));
}
