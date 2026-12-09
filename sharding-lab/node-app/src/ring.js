import crypto from "crypto";

/**
 * Consistent Hashing のリング — Spring / Python 実装と完全に同じ結果を出さなければならない。
 *
 * 注意: Java は MD5 digest の先頭 8 バイトを *符号つき 64 ビット long* として読む。
 * JavaScript の Number は整数を 53 ビットまでしか正確に表せないので、素朴に計算すると
 * 精度が崩れてルーティングがずれる。そこで BigInt.asIntN(64, ...) で
 * Java の signed long オーバーフロー挙動を正確に再現する。
 */
function hashKey(input) {
  const digest = crypto.createHash("md5").update(String(input), "utf8").digest();
  const hex = digest.subarray(0, 8).toString("hex");
  return BigInt.asIntN(64, BigInt("0x" + hex));
}

export class ConsistentHashRing {
  constructor(shardIds, virtualNodesPerShard = 150) {
    this.virtualNodesPerShard = virtualNodesPerShard;
    this.ring = new Map(); // BigInt hash -> shardId
    for (const shardId of shardIds) {
      this.#addVirtualNodes(shardId);
    }
    this.#rebuild();
  }

  addShard(shardId) {
    this.#addVirtualNodes(shardId);
    this.#rebuild();
  }

  removeShard(shardId) {
    for (const [hash, id] of this.ring.entries()) {
      if (id === shardId) this.ring.delete(hash);
    }
    this.#rebuild();
  }

  /** このキーがルーティングされる物理シャード id を返す */
  resolve(key) {
    if (this.sortedHashes.length === 0) {
      throw new Error("the shard ring is empty");
    }
    const h = hashKey(key);
    // Java の TreeMap.ceilingEntry と同じ: h 以上の最初の仮想ノードを二分探索する
    let lo = 0;
    let hi = this.sortedHashes.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (this.sortedHashes[mid] < h) lo = mid + 1;
      else hi = mid;
    }
    // リングの末尾を越えたら先頭へ wrap-around
    const idx = lo === this.sortedHashes.length ? 0 : lo;
    return this.ring.get(this.sortedHashes[idx]);
  }

  virtualNodeCount() {
    return this.ring.size;
  }

  #addVirtualNodes(shardId) {
    for (let i = 0; i < this.virtualNodesPerShard; i++) {
      this.ring.set(hashKey(`${shardId}#vnode${i}`), shardId);
    }
  }

  #rebuild() {
    this.sortedHashes = [...this.ring.keys()].sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  }
}

export { hashKey };
