/* 헤드폰(미리 듣기) 재생기: 서버가 보내는 24kHz 스테레오 PCM 조각을 이어서 재생.
   지연이 쌓이면(0.5초 넘게) 오래된 조각을 버려서 늘 짧게 유지. */
class HPPlayer extends AudioWorkletProcessor {
  constructor() {
    super();
    this.q = []; this.cur = null; this.ci = 0; this.frames = 0; this.started = false;
    this.port.onmessage = (e) => {
      const d = e.data;
      this.q.push(d); this.frames += d.length / 2;
      while (this.frames > sampleRate * 0.5 && this.q.length > 2) {
        const x = this.q.shift(); this.frames -= x.length / 2;
      }
    };
  }
  process(_inputs, outputs) {
    const L = outputs[0][0], R = outputs[0][1] || outputs[0][0], n = L.length;
    if (!this.started) {
      if (this.frames < sampleRate * 0.12) { L.fill(0); R.fill(0); return true; }
      this.started = true;
    }
    for (let i = 0; i < n; i++) {
      if (!this.cur || this.ci >= this.cur.length) {
        this.cur = this.q.shift() || null; this.ci = 0;
        if (!this.cur) { this.started = false; for (; i < n; i++) { L[i] = 0; R[i] = 0; } break; }
      }
      L[i] = this.cur[this.ci]; R[i] = this.cur[this.ci + 1]; this.ci += 2; this.frames -= 1;
    }
    return true;
  }
}
registerProcessor("hp-player", HPPlayer);
