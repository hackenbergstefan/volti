/**
 * AudioWorkletProcessor that packs mono microphone input into fixed-size
 * Float32 PCM hop frames and transfers them to the main thread for WebSocket
 * streaming. Outputs are left zeroed so microphone audio is never played back.
 */

class PianoFrames extends AudioWorkletProcessor {
  private frame: Float32Array;
  private fill = 0;

  constructor(options?: AudioWorkletNodeOptions) {
    super();
    const hop = (options?.processorOptions as { hop?: number } | undefined)?.hop;
    if (typeof hop !== "number" || !Number.isInteger(hop) || hop <= 0) {
      throw new Error("PianoFrames requires a positive integer hop size.");
    }
    this.frame = new Float32Array(hop);
  }

  override process(inputs: Float32Array[][]): boolean {
    const input = inputs[0]?.[0];
    if (!input) return true;

    let pos = 0;
    while (pos < input.length) {
      const count = Math.min(input.length - pos, this.frame.length - this.fill);
      this.frame.set(input.subarray(pos, pos + count), this.fill);
      this.fill += count;
      pos += count;

      if (this.fill === this.frame.length) {
        const size = this.frame.length;
        // Transfer the underlying ArrayBuffer to avoid copying audio data across threads.
        this.port.postMessage(this.frame.buffer, [this.frame.buffer]);
        this.frame = new Float32Array(size);
        this.fill = 0;
      }
    }
    return true;
  }
}

registerProcessor("piano-frames", PianoFrames);
