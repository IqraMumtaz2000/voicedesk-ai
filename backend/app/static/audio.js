// Microphone capture + voice activity detection (VAD) + WAV encoding.
//
// The mic stays open for the whole call. An adaptive energy-based VAD decides
// when the caller starts and stops talking. Speech that starts while the
// receptionist is talking is reported immediately (barge-in), and each finished
// utterance is delivered as a 16 kHz mono WAV ready for speech-to-text.

const TARGET_RATE = 16000;
const FRAME_MS = 20;
const START_FRAMES = 4;          // ~80 ms of speech confirms the caller started talking
const END_SILENCE_MS = 1000;     // this much silence ends the utterance
const PREROLL_MS = 300;          // keep audio from just before speech was detected
const MIN_THRESHOLD = 0.012;
const NOISE_FACTOR = 3;
const SPEAKING_BOOST = 2.2;      // stricter while the agent talks (echo protection)
const MAX_UTTERANCE_MS = 20000;

export class MicListener {
  constructor({ onSpeechStart, onUtterance, onLevel }) {
    this.onSpeechStart = onSpeechStart;
    this.onUtterance = onUtterance;
    this.onLevel = onLevel;
    this.agentSpeaking = false;
    this.paused = false;
  }

  async start() {
    this.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
    });
    this.context = new AudioContext();
    await this.context.audioWorklet.addModule("capture-worklet.js");
    this.source = this.context.createMediaStreamSource(this.stream);
    this.node = new AudioWorkletNode(this.context, "capture-processor");
    this.mute = this.context.createGain();
    this.mute.gain.value = 0;
    this.source.connect(this.node).connect(this.mute).connect(this.context.destination);

    this.frameSize = Math.round((this.context.sampleRate * FRAME_MS) / 1000);
    this.pending = [];
    this.pendingLength = 0;
    this.noise = 0.005;
    this.resetUtterance();
    this.node.port.onmessage = (event) => this.ingest(event.data);
  }

  stop() {
    this.node?.port.close();
    this.stream?.getTracks().forEach((track) => track.stop());
    this.context?.close();
  }

  resetUtterance() {
    this.speaking = false;
    this.speechFrames = 0;
    this.silenceMs = 0;
    this.utterance = [];
    this.utteranceMs = 0;
    this.preroll = [];
  }

  ingest(samples) {
    this.pending.push(samples);
    this.pendingLength += samples.length;
    while (this.pendingLength >= this.frameSize) this.processFrame(this.takeFrame());
  }

  takeFrame() {
    const frame = new Float32Array(this.frameSize);
    let offset = 0;
    while (offset < this.frameSize) {
      const head = this.pending[0];
      const needed = this.frameSize - offset;
      if (head.length <= needed) {
        frame.set(head, offset);
        offset += head.length;
        this.pending.shift();
      } else {
        frame.set(head.subarray(0, needed), offset);
        this.pending[0] = head.subarray(needed);
        offset += needed;
      }
    }
    this.pendingLength -= this.frameSize;
    return frame;
  }

  processFrame(frame) {
    let sum = 0;
    for (let i = 0; i < frame.length; i++) sum += frame[i] * frame[i];
    const rms = Math.sqrt(sum / frame.length);
    this.onLevel?.(Math.min(1, rms * 12));
    if (this.paused) return;

    const threshold = Math.max(MIN_THRESHOLD, this.noise * NOISE_FACTOR) * (this.agentSpeaking ? SPEAKING_BOOST : 1);
    const isSpeech = rms > threshold;
    if (!this.speaking) {
      if (!isSpeech) this.noise = this.noise * 0.95 + rms * 0.05;
      this.preroll.push(frame);
      if (this.preroll.length * FRAME_MS > PREROLL_MS) this.preroll.shift();
      this.speechFrames = isSpeech ? this.speechFrames + 1 : 0;
      if (this.speechFrames >= START_FRAMES) {
        this.speaking = true;
        this.utterance = [...this.preroll];
        this.utteranceMs = this.utterance.length * FRAME_MS;
        this.onSpeechStart?.();
      }
      return;
    }
    this.utterance.push(frame);
    this.utteranceMs += FRAME_MS;
    this.silenceMs = isSpeech ? 0 : this.silenceMs + FRAME_MS;
    if (this.silenceMs >= END_SILENCE_MS || this.utteranceMs >= MAX_UTTERANCE_MS) {
      const wav = encodeWav(this.utterance, this.context.sampleRate);
      this.resetUtterance();
      this.onUtterance?.(wav);
    }
  }
}

function encodeWav(frames, sourceRate) {
  const total = frames.reduce((n, f) => n + f.length, 0);
  const joined = new Float32Array(total);
  let offset = 0;
  for (const frame of frames) {
    joined.set(frame, offset);
    offset += frame.length;
  }
  const samples = downsample(joined, sourceRate, TARGET_RATE);
  const buffer = new ArrayBuffer(44 + samples.length * 2);
  const view = new DataView(buffer);
  const writeString = (at, text) => [...text].forEach((c, i) => view.setUint8(at + i, c.charCodeAt(0)));
  writeString(0, "RIFF");
  view.setUint32(4, 36 + samples.length * 2, true);
  writeString(8, "WAVE");
  writeString(12, "fmt ");
  view.setUint32(16, 16, true);
  view.setUint16(20, 1, true);
  view.setUint16(22, 1, true);
  view.setUint32(24, TARGET_RATE, true);
  view.setUint32(28, TARGET_RATE * 2, true);
  view.setUint16(32, 2, true);
  view.setUint16(34, 16, true);
  writeString(36, "data");
  view.setUint32(40, samples.length * 2, true);
  for (let i = 0; i < samples.length; i++) {
    const s = Math.max(-1, Math.min(1, samples[i]));
    view.setInt16(44 + i * 2, s < 0 ? s * 0x8000 : s * 0x7fff, true);
  }
  return new Blob([buffer], { type: "audio/wav" });
}

function downsample(samples, fromRate, toRate) {
  if (fromRate === toRate) return samples;
  const ratio = fromRate / toRate;
  const length = Math.floor(samples.length / ratio);
  const result = new Float32Array(length);
  for (let i = 0; i < length; i++) {
    const start = Math.floor(i * ratio);
    const end = Math.min(samples.length, Math.floor((i + 1) * ratio));
    let sum = 0;
    for (let j = start; j < end; j++) sum += samples[j];
    result[i] = sum / Math.max(1, end - start);
  }
  return result;
}
