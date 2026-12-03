import assert from "node:assert/strict";
import test from "node:test";
import { LiveVoiceCapture } from "../lib/live-voice-capture";
import { VoiceActivityDetector } from "../lib/live-voice-activity";

test("live capture submits one bounded utterance and releases its microphone", async () => {
  const original = {
    audioContext: globalThis.AudioContext,
    mediaRecorder: globalThis.MediaRecorder,
    navigator: globalThis.navigator,
    requestFrame: globalThis.requestAnimationFrame,
    cancelFrame: globalThis.cancelAnimationFrame,
  };
  const frames: FrameRequestCallback[] = [];
  const meter = { level: 0 };
  let now = 0;
  let stoppedTracks = 0;
  let closedContexts = 0;
  let speechEnds = 0;
  const utterances: Blob[] = [];

  class FakeRecorder {
    static isTypeSupported() { return false; }
    static nextEmpty = false;
    state = "inactive";
    mimeType = "audio/webm";
    ondataavailable: ((event: { data: Blob }) => void) | null = null;
    onstop: (() => void) | null = null;
    onerror: (() => void) | null = null;
    constructor(_stream: MediaStream) {}
    start() { this.state = "recording"; }
    stop() {
      this.state = "inactive";
      this.ondataavailable?.({ data: FakeRecorder.nextEmpty ? new Blob([]) : new Blob(["utterance"]) });
      this.onstop?.();
    }
  }
  class FakeAudioContext {
    state = "running";
    async resume() {}
    createMediaStreamSource(_stream: MediaStream) {
      return { connect() {}, disconnect() {} };
    }
    createAnalyser() {
      return {
        fftSize: 0,
        getFloatTimeDomainData(samples: Float32Array) {
          samples.fill(meter.level);
        },
      };
    }
    async close() { closedContexts += 1; }
  }

  Object.defineProperty(globalThis, "AudioContext", { configurable: true, value: FakeAudioContext });
  Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: FakeRecorder });
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { mediaDevices: { getUserMedia: async () => ({
      getTracks: () => [{ stop: () => { stoppedTracks += 1; }, removeEventListener() {} }],
      getAudioTracks: () => [],
    }) } },
  });
  globalThis.requestAnimationFrame = (callback) => {
    frames.push(callback);
    return frames.length;
  };
  globalThis.cancelAnimationFrame = () => undefined;

  const session = new LiveVoiceCapture({
    detector: new VoiceActivityDetector({
      threshold: 0.05, speechMs: 100, silenceMs: 300, maxUtteranceMs: 30_000,
    }),
    now: () => now,
    onSpeechStart: () => undefined,
    onSpeechEnd: () => { speechEnds += 1; },
    onAudio: async (blob) => { utterances.push(blob); },
    onError: (message) => { throw new Error(message); },
  });
  const tick = (level: number, timeMs: number) => {
    meter.level = level;
    now = timeMs;
    const frame = frames.shift();
    assert.ok(frame);
    frame(timeMs);
  };

  try {
    await session.start();
    tick(0.01, 0);
    tick(0.08, 100);
    tick(0.08, 220);
    tick(0.01, 300);
    tick(0.01, 650);
    await Promise.resolve();
    assert.equal(utterances.length, 1);
    assert.equal(await utterances[0].text(), "utterance");
    assert.equal(speechEnds, 1);
    FakeRecorder.nextEmpty = true;
    tick(0.08, 700);
    tick(0.08, 820);
    tick(0.01, 900);
    tick(0.01, 1_250);
    await Promise.resolve();
    assert.equal(speechEnds, 2);
    assert.equal(utterances.length, 1);
    session.stop();
    assert.equal(stoppedTracks, 1);
    await Promise.resolve();
    assert.equal(closedContexts, 1);
  } finally {
    session.stop();
    Object.defineProperty(globalThis, "AudioContext", { configurable: true, value: original.audioContext });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: original.mediaRecorder });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: original.navigator });
    globalThis.requestAnimationFrame = original.requestFrame;
    globalThis.cancelAnimationFrame = original.cancelFrame;
  }
});

test("live capture releases a granted microphone when audio setup fails", async () => {
  const originalContext = globalThis.AudioContext;
  const originalNavigator = globalThis.navigator;
  let stopped = 0;
  Object.defineProperty(globalThis, "AudioContext", {
    configurable: true,
    value: class {
      state = "running";
      async resume() {}
      createMediaStreamSource() { throw new Error("audio setup failed"); }
      async close() {}
    },
  });
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { mediaDevices: { getUserMedia: async () => ({
      getAudioTracks: () => [],
      getTracks: () => [{ removeEventListener() {}, stop() { stopped += 1; } }],
    }) } },
  });
  const capture = new LiveVoiceCapture({
    detector: new VoiceActivityDetector({ threshold: 0.05, speechMs: 0, silenceMs: 800, maxUtteranceMs: 30_000 }),
    now: () => 0,
    onSpeechStart: () => undefined,
    onAudio: async () => undefined,
    onError: () => undefined,
  });
  try {
    await assert.rejects(capture.start(), /audio setup failed/);
    assert.equal(stopped, 1);
  } finally {
    capture.stop();
    Object.defineProperty(globalThis, "AudioContext", { configurable: true, value: originalContext });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: originalNavigator });
  }
});

test("live capture releases a late microphone after the user stops waiting", async () => {
  const originalContext = globalThis.AudioContext;
  const originalNavigator = globalThis.navigator;
  let grant: ((stream: MediaStream) => void) | undefined;
  let stopped = 0;
  Object.defineProperty(globalThis, "AudioContext", {
    configurable: true,
    value: class {
      state = "running";
      async resume() {}
      async close() {}
    },
  });
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { mediaDevices: { getUserMedia: () => new Promise<MediaStream>((resolve) => { grant = resolve; }) } },
  });
  const capture = new LiveVoiceCapture({
    detector: new VoiceActivityDetector({ threshold: 0.05, speechMs: 0, silenceMs: 800, maxUtteranceMs: 30_000 }),
    now: () => 0,
    onSpeechStart: () => undefined,
    onAudio: async () => undefined,
    onError: () => undefined,
  });
  try {
    const starting = capture.start();
    capture.stop();
    assert.ok(grant);
    grant({ getTracks: () => [{ stop() { stopped += 1; } }] } as unknown as MediaStream);
    await starting;
    assert.equal(stopped, 1);
  } finally {
    capture.stop();
    Object.defineProperty(globalThis, "AudioContext", { configurable: true, value: originalContext });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: originalNavigator });
  }
});

test("live capture releases the microphone if recorder stop throws", async () => {
  const original = {
    audioContext: globalThis.AudioContext,
    mediaRecorder: globalThis.MediaRecorder,
    navigator: globalThis.navigator,
    requestFrame: globalThis.requestAnimationFrame,
    cancelFrame: globalThis.cancelAnimationFrame,
  };
  const frames: FrameRequestCallback[] = [];
  let level = 0;
  let now = 0;
  let stopped = 0;
  const errors: string[] = [];
  class ThrowingRecorder {
    static isTypeSupported() { return false; }
    state = "inactive";
    start() { this.state = "recording"; }
    stop(): never { throw new Error("recorder failed"); }
  }
  class FakeContext {
    state = "running";
    async resume() {}
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createAnalyser() { return { fftSize: 0, getFloatTimeDomainData(samples: Float32Array) { samples.fill(level); } }; }
    async close() {}
  }
  Object.defineProperty(globalThis, "AudioContext", { configurable: true, value: FakeContext });
  Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: ThrowingRecorder });
  Object.defineProperty(globalThis, "navigator", {
    configurable: true,
    value: { mediaDevices: { getUserMedia: async () => ({
      getAudioTracks: () => [],
      getTracks: () => [{ removeEventListener() {}, stop() { stopped += 1; } }],
    }) } },
  });
  globalThis.requestAnimationFrame = (callback) => { frames.push(callback); return frames.length; };
  globalThis.cancelAnimationFrame = () => undefined;
  const capture = new LiveVoiceCapture({
    detector: new VoiceActivityDetector({ threshold: 0.05, speechMs: 0, silenceMs: 100, maxUtteranceMs: 30_000 }),
    now: () => now,
    onSpeechStart: () => undefined,
    onAudio: async () => undefined,
    onError: (message) => { errors.push(message); },
  });
  const tick = (value: number, time: number) => {
    level = value;
    now = time;
    const callback = frames.shift();
    assert.ok(callback);
    callback(time);
  };
  try {
    await capture.start();
    tick(0.08, 0);
    tick(0.01, 10);
    tick(0.01, 120);
    assert.deepEqual(errors, ["voice_recording_failed"]);
    assert.equal(stopped, 1);
  } finally {
    capture.stop();
    Object.defineProperty(globalThis, "AudioContext", { configurable: true, value: original.audioContext });
    Object.defineProperty(globalThis, "MediaRecorder", { configurable: true, value: original.mediaRecorder });
    Object.defineProperty(globalThis, "navigator", { configurable: true, value: original.navigator });
    globalThis.requestAnimationFrame = original.requestFrame;
    globalThis.cancelAnimationFrame = original.cancelFrame;
  }
});
