import assert from "node:assert/strict";
import test from "node:test";
import { VoiceActivityDetector } from "../lib/live-voice-activity";

test("live voice starts after sustained speech and stops after silence", () => {
  const detector = new VoiceActivityDetector({
    threshold: 0.05,
    speechMs: 120,
    silenceMs: 800,
    maxUtteranceMs: 30_000,
  });

  assert.equal(detector.sample(0.01, 0), null);
  assert.equal(detector.sample(0.08, 100), null);
  assert.equal(detector.sample(0.08, 250), "start");
  assert.equal(detector.sample(0.08, 400), null);
  assert.equal(detector.sample(0.01, 500), null);
  assert.equal(detector.sample(0.01, 1_350), "stop");
  assert.equal(detector.sample(0.01, 1_500), null);
});

test("live voice bounds a continuous utterance", () => {
  const detector = new VoiceActivityDetector({
    threshold: 0.05,
    speechMs: 120,
    silenceMs: 800,
    maxUtteranceMs: 30_000,
  });

  assert.equal(detector.sample(0.08, 0), null);
  assert.equal(detector.sample(0.08, 150), "start");
  assert.equal(detector.sample(0.08, 30_149), null);
  assert.equal(detector.sample(0.08, 30_150), "stop");
});
