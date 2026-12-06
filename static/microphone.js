class PianoFrames extends AudioWorkletProcessor {
  constructor({ processorOptions: { hop } }) {
    super();
    this.frame = new Float32Array(hop);
    this.fill = 0;
  }
  process(inputs) {
    const input = inputs[0][0];
    if (!input) return true;
    let pos = 0;
    while (pos < input.length) {
      const n = Math.min(input.length - pos, this.frame.length - this.fill);
      this.frame.set(input.subarray(pos, pos + n), this.fill);
      this.fill += n;
      pos += n;
      if (this.fill === this.frame.length) {
        const size = this.frame.length;
        this.port.postMessage(this.frame.buffer, [this.frame.buffer]);
        this.frame = new Float32Array(size);
        this.fill = 0;
      }
    }
    return true;
  }
}
registerProcessor("piano-frames", PianoFrames);
