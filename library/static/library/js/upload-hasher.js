(() => {
  const yieldMainThread = () => {
    if (typeof scheduler !== "undefined" && typeof scheduler.yield === "function") {
      return scheduler.yield();
    }
    return new Promise((resolve) => setTimeout(resolve, 0));
  };

  const SHA256_K = new Uint32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ]);

  const rotr32 = (val, bits) => (val >>> bits) | (val << (32 - bits));

  const createSha256Hasher = () => {
    const state = new Uint32Array([
      0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19,
    ]);
    const block = new Uint8Array(64);
    const w = new Uint32Array(64);
    let blockLen = 0;
    let totalBytes = 0;

    const compress = (bytes, offset) => {
      for (let i = 0; i < 16; i += 1) {
        const j = offset + i * 4;
        w[i] =
          ((bytes[j] << 24) | (bytes[j + 1] << 16) | (bytes[j + 2] << 8) | bytes[j + 3]) >>> 0;
      }
      for (let i = 16; i < 64; i += 1) {
        const w15 = w[i - 15];
        const w2 = w[i - 2];
        const s0 = (rotr32(w15, 7) ^ rotr32(w15, 18) ^ (w15 >>> 3)) >>> 0;
        const s1 = (rotr32(w2, 17) ^ rotr32(w2, 19) ^ (w2 >>> 10)) >>> 0;
        w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
      }
      let a = state[0];
      let b = state[1];
      let c = state[2];
      let d = state[3];
      let e = state[4];
      let f = state[5];
      let g = state[6];
      let h = state[7];
      for (let i = 0; i < 64; i += 1) {
        const S1 = (rotr32(e, 6) ^ rotr32(e, 11) ^ rotr32(e, 25)) >>> 0;
        const ch = ((e & f) ^ (~e & g)) >>> 0;
        const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
        const S0 = (rotr32(a, 2) ^ rotr32(a, 13) ^ rotr32(a, 22)) >>> 0;
        const maj = ((a & b) ^ (a & c) ^ (b & c)) >>> 0;
        const temp2 = (S0 + maj) >>> 0;
        h = g;
        g = f;
        f = e;
        e = (d + temp1) >>> 0;
        d = c;
        c = b;
        b = a;
        a = (temp1 + temp2) >>> 0;
      }
      state[0] = (state[0] + a) >>> 0;
      state[1] = (state[1] + b) >>> 0;
      state[2] = (state[2] + c) >>> 0;
      state[3] = (state[3] + d) >>> 0;
      state[4] = (state[4] + e) >>> 0;
      state[5] = (state[5] + f) >>> 0;
      state[6] = (state[6] + g) >>> 0;
      state[7] = (state[7] + h) >>> 0;
    };

    const update = (chunk) => {
      if (!chunk || !chunk.length) return;
      totalBytes += chunk.length;
      let offset = 0;
      if (blockLen > 0) {
        const take = Math.min(64 - blockLen, chunk.length);
        block.set(chunk.subarray(0, take), blockLen);
        blockLen += take;
        offset += take;
        if (blockLen === 64) {
          compress(block, 0);
          blockLen = 0;
        }
      }
      while (offset + 64 <= chunk.length) {
        compress(chunk, offset);
        offset += 64;
      }
      if (offset < chunk.length) {
        block.set(chunk.subarray(offset), 0);
        blockLen = chunk.length - offset;
      }
    };

    const digestHex = () => {
      const bitLen = totalBytes * 8;
      const hi = Math.floor(bitLen / 0x100000000) >>> 0;
      const lo = bitLen >>> 0;
      block[blockLen] = 0x80;
      blockLen += 1;
      if (blockLen > 56) {
        block.fill(0, blockLen, 64);
        compress(block, 0);
        blockLen = 0;
      }
      block.fill(0, blockLen, 56);
      block[56] = (hi >>> 24) & 0xff;
      block[57] = (hi >>> 16) & 0xff;
      block[58] = (hi >>> 8) & 0xff;
      block[59] = hi & 0xff;
      block[60] = (lo >>> 24) & 0xff;
      block[61] = (lo >>> 16) & 0xff;
      block[62] = (lo >>> 8) & 0xff;
      block[63] = lo & 0xff;
      compress(block, 0);
      let hex = "";
      for (let i = 0; i < 8; i += 1) {
        hex += state[i].toString(16).padStart(8, "0");
      }
      return hex;
    };

    return { update, digestHex };
  };

  const createAbortError = () => {
    const err = new Error("Aborted");
    err.name = "AbortError";
    return err;
  };

  const canClientHash = () =>
    Boolean(
      typeof window !== "undefined" &&
        window.isSecureContext &&
        window.crypto &&
        window.crypto.subtle &&
        typeof window.crypto.subtle.digest === "function"
    );

  const readBlobSliceBytes = async (slice) => {
    if (typeof slice.arrayBuffer === "function") {
      return await slice.arrayBuffer();
    }
    if (typeof FileReader !== "undefined") {
      return await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve(reader.result);
        reader.onerror = () => reject(reader.error || new Error("Failed to read slice"));
        reader.readAsArrayBuffer(slice);
      });
    }
    throw new Error("Blob slice cannot be read");
  };

  const SLICE_BYTES = 4 * 1024 * 1024;

  const computeSha256Hex = async (blobOrFile, { signal, onProgress, fastPathLimit } = {}) => {
    if (!blobOrFile) return "";
    if (signal?.aborted) throw createAbortError();
    const size = Math.max(0, Number(blobOrFile.size || 0));
    const fastLimit = Math.max(24 * 1024 * 1024, Number(fastPathLimit || 0));
    const subtleAvailable = canClientHash();

    if (
      subtleAvailable &&
      !onProgress &&
      typeof blobOrFile.arrayBuffer === "function" &&
      size <= fastLimit
    ) {
      const buf = await blobOrFile.arrayBuffer();
      if (signal?.aborted) throw createAbortError();
      const digestBuf = await window.crypto.subtle.digest("SHA-256", buf);
      return Array.from(new Uint8Array(digestBuf))
        .map((b) => b.toString(16).padStart(2, "0"))
        .join("");
    }

    if (typeof blobOrFile.slice === "function") {
      const hasher = createSha256Hasher();
      if (size === 0) {
        onProgress?.(0, 0);
        return hasher.digestHex();
      }
      for (let offset = 0; offset < size; offset += SLICE_BYTES) {
        if (signal?.aborted) throw createAbortError();
        const end = Math.min(size, offset + SLICE_BYTES);
        const expectedBytes = end - offset;
        const slice = blobOrFile.slice(offset, end);
        const buf = await readBlobSliceBytes(slice);
        if (signal?.aborted) throw createAbortError();
        const bytes = new Uint8Array(buf);
        if (bytes.byteLength !== expectedBytes) {
          throw new Error(`Incomplete slice read: expected ${expectedBytes} bytes, got ${bytes.byteLength}`);
        }
        hasher.update(bytes);
        onProgress?.(Math.min(size, offset + bytes.byteLength), size);
        if (end < size) {
          await yieldMainThread();
        }
      }
      return hasher.digestHex();
    }

    if (typeof blobOrFile.arrayBuffer === "function") {
      const buf = await blobOrFile.arrayBuffer();
      if (signal?.aborted) throw createAbortError();
      if (subtleAvailable) {
        const digestBuf = await window.crypto.subtle.digest("SHA-256", buf);
        onProgress?.(size, size);
        return Array.from(new Uint8Array(digestBuf))
          .map((b) => b.toString(16).padStart(2, "0"))
          .join("");
      }
      const hasher = createSha256Hasher();
      hasher.update(new Uint8Array(buf));
      onProgress?.(size, size);
      return hasher.digestHex();
    }
    return "";
  };

  window.TeamInfoUploadHasher = {
    SLICE_BYTES,
    yieldMainThread,
    canClientHash,
    createSha256Hasher,
    computeSha256Hex,
  };
})();
