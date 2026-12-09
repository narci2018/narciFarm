/* Lightweight Zero-Dependency QR Code SVG Generator (Byte Mode, Versions 1..8 ECC-L)
 * Exposes window.renderQrSvg(text, sizePx) and window.generateQrMatrix(text)
 */
(function (root) {
  'use strict';

  // Version -> [totalCodewords, ecCodewordsPerBlock, [block1Count, block1DataCw, block2Count, block2DataCw]] for ECC-L
  const VER_INFO = {
    1: [26, 7, 1, 19, 0, 0],
    2: [44, 10, 1, 34, 0, 0],
    3: [70, 15, 1, 55, 0, 0],
    4: [100, 20, 1, 80, 0, 0],
    5: [134, 26, 1, 108, 0, 0],
    6: [172, 18, 2, 68, 0, 0],
    7: [196, 20, 2, 78, 0, 0],
    8: [242, 24, 2, 97, 0, 0],
  };

  const ALIGN_POS = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
  };

  const GF_EXP = new Uint8Array(512);
  const GF_LOG = new Uint8Array(256);
  (function initGf() {
    let x = 1;
    for (let i = 0; i < 255; i++) {
      GF_EXP[i] = x;
      GF_LOG[x] = i;
      x <<= 1;
      if (x & 0x100) x ^= 0x11d;
    }
    for (let i = 255; i < 512; i++) GF_EXP[i] = GF_EXP[i - 255];
  })();

  function gfMul(a, b) {
    return a === 0 || b === 0 ? 0 : GF_EXP[GF_LOG[a] + GF_LOG[b]];
  }

  function rsGenerator(degree) {
    let poly = [1];
    for (let i = 0; i < degree; i++) {
      const next = new Array(poly.length + 1).fill(0);
      const factor = GF_EXP[i];
      for (let j = 0; j < poly.length; j++) {
        next[j] ^= poly[j];
        next[j + 1] ^= gfMul(poly[j], factor);
      }
      poly = next;
    }
    return poly;
  }

  function rsRemainder(data, ecCount) {
    const gen = rsGenerator(ecCount);
    const res = new Array(data.length + ecCount).fill(0);
    for (let i = 0; i < data.length; i++) res[i] = data[i];
    for (let i = 0; i < data.length; i++) {
      const coef = res[i];
      if (coef !== 0) {
        for (let j = 0; j < gen.length; j++) {
          res[i + j] ^= gfMul(gen[j], coef);
        }
      }
    }
    return res.slice(data.length);
  }

  function toUtf8Bytes(str) {
    if (typeof TextEncoder !== 'undefined') return Array.from(new TextEncoder().encode(str));
    const out = [];
    for (let i = 0; i < str.length; i++) out.push(str.charCodeAt(i) & 0xff);
    return out;
  }

  function encodeData(bytes) {
    let ver = 1;
    for (; ver <= 8; ver++) {
      const info = VER_INFO[ver];
      const cap = info[2] * info[3] + info[4] * info[5];
      if (bytes.length + 2 <= cap) break;
    }
    if (ver > 8) throw new Error('QR payload too long');

    const info = VER_INFO[ver];
    const ecPerBlock = info[1];
    const b1Count = info[2];
    const b1Cap = info[3];
    const b2Count = info[4];
    const b2Cap = info[5];
    const totalDataCw = b1Count * b1Cap + b2Count * b2Cap;

    const bits = [];
    const pushBits = (val, len) => {
      for (let i = len - 1; i >= 0; i--) bits.push((val >>> i) & 1);
    };

    pushBits(0b0100, 4); // Byte mode
    pushBits(bytes.length, 8); // Versions 1..9 use 8-bit length
    for (const b of bytes) pushBits(b, 8);

    const maxBits = totalDataCw * 8;
    const term = Math.min(4, maxBits - bits.length);
    pushBits(0, term);
    while (bits.length % 8 !== 0) bits.push(0);

    const pad = [0xec, 0x11];
    let pIdx = 0;
    while (bits.length < maxBits) {
      pushBits(pad[pIdx % 2], 8);
      pIdx++;
    }

    const codewords = [];
    for (let i = 0; i < bits.length; i += 8) {
      let byte = 0;
      for (let j = 0; j < 8; j++) byte = (byte << 1) | bits[i + j];
      codewords.push(byte);
    }

    const dataBlocks = [];
    const ecBlocks = [];
    let offset = 0;
    for (let i = 0; i < b1Count; i++) {
      const blk = codewords.slice(offset, offset + b1Cap);
      offset += b1Cap;
      dataBlocks.push(blk);
      ecBlocks.push(rsRemainder(blk, ecPerBlock));
    }
    for (let i = 0; i < b2Count; i++) {
      const blk = codewords.slice(offset, offset + b2Cap);
      offset += b2Cap;
      dataBlocks.push(blk);
      ecBlocks.push(rsRemainder(blk, ecPerBlock));
    }

    const interleaved = [];
    const maxDataLen = Math.max(b1Cap, b2Cap);
    for (let i = 0; i < maxDataLen; i++) {
      for (const blk of dataBlocks) if (i < blk.length) interleaved.push(blk[i]);
    }
    for (let i = 0; i < ecPerBlock; i++) {
      for (const blk of ecBlocks) interleaved.push(blk[i]);
    }

    return { ver, finalBytes: interleaved };
  }

  function buildMatrix(ver, finalBytes) {
    const size = ver * 4 + 17;
    const mod = Array.from({ length: size }, () => new Int8Array(size));
    const fixed = Array.from({ length: size }, () => new Uint8Array(size));

    function setFixed(r, c, val) {
      if (r < 0 || c < 0 || r >= size || c >= size) return;
      mod[r][c] = val ? 1 : 0;
      fixed[r][c] = 1;
    }

    function drawFinder(top, left) {
      for (let dr = -1; dr <= 7; dr++) {
        for (let dc = -1; dc <= 7; dc++) {
          const r = top + dr;
          const c = left + dc;
          if (r < 0 || c < 0 || r >= size || c >= size) continue;
          const inBox = dr >= 0 && dr <= 6 && dc >= 0 && dc <= 6;
          const dark = inBox && (
            dr === 0 || dr === 6 || dc === 0 || dc === 6 ||
            (dr >= 2 && dr <= 4 && dc >= 2 && dc <= 4)
          );
          setFixed(r, c, dark ? 1 : 0);
        }
      }
    }

    drawFinder(0, 0);
    drawFinder(0, size - 7);
    drawFinder(size - 7, 0);

    for (let i = 8; i < size - 8; i++) {
      setFixed(6, i, i % 2 === 0 ? 1 : 0);
      setFixed(i, 6, i % 2 === 0 ? 1 : 0);
    }

    const align = ALIGN_POS[ver] || [];
    for (const r of align) {
      for (const c of align) {
        if (
          (r === align[0] && c === align[0]) ||
          (r === align[0] && c === align[align.length - 1]) ||
          (r === align[align.length - 1] && c === align[0])
        ) continue;
        for (let dr = -2; dr <= 2; dr++) {
          for (let dc = -2; dc <= 2; dc++) {
            const dark = Math.max(Math.abs(dr), Math.abs(dc)) !== 1;
            setFixed(r + dr, c + dc, dark ? 1 : 0);
          }
        }
      }
    }

    // Format info placeholders + dark module
    for (let i = 0; i < 9; i++) {
      if (i !== 6) { setFixed(8, i, 0); setFixed(i, 8, 0); }
    }
    for (let i = 0; i < 8; i++) {
      setFixed(8, size - 1 - i, 0);
      setFixed(size - 1 - i, 8, 0);
    }
    setFixed(size - 8, 8, 1);

    // Reserve version info area for version >= 7
    if (ver >= 7) {
      let remV = ver << 12;
      for (let bit = 17; bit >= 12; bit--) {
        if ((remV >>> bit) & 1) remV ^= (0x1f25 << (bit - 12));
      }
      const val = (ver << 12) | (remV & 0xfff);
      for (let i = 0; i < 18; i++) {
        const b = (val >>> i) & 1;
        const row = Math.floor(i / 3);
        const col = size - 11 + (i % 3);
        setFixed(row, col, b);
        setFixed(col, row, b);
      }
    }

    // Place data bits in zigzag
    const bitStream = [];
    for (const b of finalBytes) {
      for (let k = 7; k >= 0; k--) bitStream.push((b >>> k) & 1);
    }

    let bitIdx = 0;
    let upward = true;
    for (let right = size - 1; right >= 1; right -= 2) {
      if (right === 6) right = 5;
      for (let step = 0; step < size; step++) {
        const r = upward ? size - 1 - step : step;
        for (let dx = 0; dx < 2; dx++) {
          const c = right - dx;
          if (!fixed[r][c]) {
            mod[r][c] = bitIdx < bitStream.length ? bitStream[bitIdx++] : 0;
          }
        }
      }
      upward = !upward;
    }

    function applyFormat(grid, mask) {
      const data = (0b01 << 3) | mask; // ECC-L = 01
      let rem = data << 10;
      for (let bit = 14; bit >= 10; bit--) {
        if ((rem >>> bit) & 1) rem ^= (0x537 << (bit - 10));
      }
      const bits = ((data << 10) | (rem & 0x3ff)) ^ 0x5412;
      // Copy 1: MSB (bit 14) at (8,0) .. LSB (bit 0) at (0,8)
      for (let i = 0; i <= 5; i++) grid[8][i] = (bits >>> (14 - i)) & 1;
      grid[8][7] = (bits >>> 8) & 1;
      grid[8][8] = (bits >>> 7) & 1;
      grid[7][8] = (bits >>> 6) & 1;
      for (let i = 0; i <= 5; i++) grid[i][8] = (bits >>> i) & 1;
      // Copy 2: MSB (bit 14) at (size-1,8)..(size-7,8), bit 7..0 at (8,size-8)..(8,size-1)
      for (let i = 0; i < 7; i++) grid[size - 1 - i][8] = (bits >>> (14 - i)) & 1;
      for (let i = 0; i < 8; i++) grid[8][size - 8 + i] = (bits >>> (7 - i)) & 1;
      grid[size - 8][8] = 1;
    }

    function maskFn(mask, r, c) {
      switch (mask) {
        case 0: return (r + c) % 2 === 0;
        case 1: return r % 2 === 0;
        case 2: return c % 3 === 0;
        case 3: return (r + c) % 3 === 0;
        case 4: return (Math.floor(r / 2) + Math.floor(c / 3)) % 2 === 0;
        case 5: return ((r * c) % 2 + (r * c) % 3) === 0;
        case 6: return (((r * c) % 2 + (r * c) % 3) % 2) === 0;
        default: return (((r + c) % 2 + (r * c) % 3) % 2) === 0;
      }
    }

    function penalty(grid) {
      let score = 0;
      for (let r = 0; r < size; r++) {
        let run = 1;
        for (let c = 1; c < size; c++) {
          if (grid[r][c] === grid[r][c - 1]) run++;
          else { if (run >= 5) score += run - 2; run = 1; }
        }
        if (run >= 5) score += run - 2;
      }
      for (let c = 0; c < size; c++) {
        let run = 1;
        for (let r = 1; r < size; r++) {
          if (grid[r][c] === grid[r - 1][c]) run++;
          else { if (run >= 5) score += run - 2; run = 1; }
        }
        if (run >= 5) score += run - 2;
      }
      for (let r = 0; r < size - 1; r++) {
        for (let c = 0; c < size - 1; c++) {
          const s = grid[r][c] + grid[r][c + 1] + grid[r + 1][c] + grid[r + 1][c + 1];
          if (s === 0 || s === 4) score += 3;
        }
      }
      return score;
    }

    let bestGrid = null;
    let bestScore = Infinity;
    for (let mask = 0; mask < 8; mask++) {
      const g = mod.map((row, r) => row.map((v, c) => (!fixed[r][c] && maskFn(mask, r, c)) ? (v ^ 1) : v));
      applyFormat(g, mask);
      const sc = penalty(g);
      if (sc < bestScore) {
        bestScore = sc;
        bestGrid = g;
      }
    }
    return bestGrid;
  }

  function generateQrMatrix(text) {
    const { ver, finalBytes } = encodeData(toUtf8Bytes(String(text || '')));
    return buildMatrix(ver, finalBytes);
  }

  function renderQrSvg(text, sizePx = 180) {
    const grid = generateQrMatrix(text);
    const n = grid.length;
    const quiet = 4;
    const total = n + quiet * 2;
    let d = '';
    for (let r = 0; r < n; r++) {
      for (let c = 0; c < n; c++) {
        if (grid[r][c]) d += `M${c + quiet},${r + quiet}h1v1h-1z`;
      }
    }
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}" width="${sizePx}" height="${sizePx}" shape-rendering="crispEdges"><rect width="${total}" height="${total}" fill="#ffffff"/><path d="${d}" fill="#0b0e11"/></svg>`;
  }

  root.generateQrMatrix = generateQrMatrix;
  root.renderQrSvg = renderQrSvg;
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = { generateQrMatrix, renderQrSvg };
  }
})(typeof window !== 'undefined' ? window : globalThis);
