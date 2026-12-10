/* Small SHA-256 for the upload page.
   It reads a file in slices, so a big file does not go into memory at once.
   The page uses it to find files that are already on the drive. */
(function (root) {
  const K = new Uint32Array(64);
  const H0 = new Uint32Array(8);

  (function setup() {
    const primes = [];
    for (let n = 2; primes.length < 64; n += 1) {
      let isPrime = true;
      for (let d = 2; d * d <= n; d += 1) {
        if (n % d === 0) { isPrime = false; break; }
      }
      if (isPrime) { primes.push(n); }
    }
    function part(x) { return x - Math.floor(x); }
    for (let i = 0; i < 64; i += 1) {
      K[i] = Math.floor(part(Math.cbrt(primes[i])) * 4294967296) >>> 0;
    }
    const roots = [2, 3, 5, 7, 11, 13, 17, 19];
    for (let i = 0; i < 8; i += 1) {
      H0[i] = Math.floor(part(Math.sqrt(roots[i])) * 4294967296) >>> 0;
    }
  }());

  function rotr(value, bits) {
    return (value >>> bits) | (value << (32 - bits));
  }

  const W = new Uint32Array(64);

  function compress(H, bytes, offset) {
    for (let i = 0; i < 16; i += 1) {
      const j = offset + i * 4;
      W[i] = ((bytes[j] << 24) | (bytes[j + 1] << 16) | (bytes[j + 2] << 8) | bytes[j + 3]) >>> 0;
    }
    for (let i = 16; i < 64; i += 1) {
      const s0 = rotr(W[i - 15], 7) ^ rotr(W[i - 15], 18) ^ (W[i - 15] >>> 3);
      const s1 = rotr(W[i - 2], 17) ^ rotr(W[i - 2], 19) ^ (W[i - 2] >>> 10);
      W[i] = (W[i - 16] + s0 + W[i - 7] + s1) >>> 0;
    }
    let a = H[0]; let b = H[1]; let c = H[2]; let d = H[3];
    let e = H[4]; let f = H[5]; let g = H[6]; let h = H[7];
    for (let i = 0; i < 64; i += 1) {
      const s1 = rotr(e, 6) ^ rotr(e, 11) ^ rotr(e, 25);
      const ch = (e & f) ^ (~e & g);
      const t1 = (h + s1 + ch + K[i] + W[i]) >>> 0;
      const s0 = rotr(a, 2) ^ rotr(a, 13) ^ rotr(a, 22);
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const t2 = (s0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + t1) >>> 0;
      d = c; c = b; b = a; a = (t1 + t2) >>> 0;
    }
    H[0] = (H[0] + a) >>> 0; H[1] = (H[1] + b) >>> 0; H[2] = (H[2] + c) >>> 0;
    H[3] = (H[3] + d) >>> 0; H[4] = (H[4] + e) >>> 0; H[5] = (H[5] + f) >>> 0;
    H[6] = (H[6] + g) >>> 0; H[7] = (H[7] + h) >>> 0;
  }

  function create() {
    const H = H0.slice();
    const buffer = new Uint8Array(64);
    let held = 0;
    let length = 0;

    function update(chunk) {
      length += chunk.length;
      let i = 0;
      if (held) {
        const take = Math.min(64 - held, chunk.length);
        buffer.set(chunk.subarray(0, take), held);
        held += take;
        i = take;
        if (held === 64) { compress(H, buffer, 0); held = 0; }
      }
      for (; i + 64 <= chunk.length; i += 64) { compress(H, chunk, i); }
      if (i < chunk.length) {
        buffer.set(chunk.subarray(i), 0);
        held = chunk.length - i;
      }
    }

    function digest() {
      const bits = length * 8;
      const size = held < 56 ? 64 : 128;
      const tail = new Uint8Array(size);
      tail.set(buffer.subarray(0, held), 0);
      tail[held] = 0x80;
      const view = new DataView(tail.buffer);
      view.setUint32(size - 8, Math.floor(bits / 4294967296));
      view.setUint32(size - 4, bits >>> 0);
      for (let i = 0; i < size; i += 64) { compress(H, tail, i); }
      let hex = '';
      for (let i = 0; i < 8; i += 1) { hex += H[i].toString(16).padStart(8, '0'); }
      return hex;
    }

    return { update: update, digest: digest };
  }

  async function hashFile(file, onProgress) {
    const hasher = create();
    const step = 4 * 1024 * 1024;
    for (let offset = 0; offset < file.size; offset += step) {
      const end = Math.min(offset + step, file.size);
      hasher.update(new Uint8Array(await file.slice(offset, end).arrayBuffer()));
      if (onProgress) { onProgress(end); }
    }
    return hasher.digest();
  }

  root.Sha256 = { create: create, hashFile: hashFile };
}(typeof window !== 'undefined' ? window : globalThis));
