import assert from "node:assert/strict";
import test from "node:test";
import React, { act } from "react";
import { createRoot } from "react-dom/client";
import { Window } from "happy-dom";

const browser = new Window({ url: "http://localhost/" });

function installGlobal(name: string, value: unknown) {
  Object.defineProperty(globalThis, name, {
    configurable: true,
    writable: true,
    value,
  });
}

installGlobal("window", browser);
installGlobal("document", browser.document);
installGlobal("navigator", browser.navigator);
installGlobal("HTMLElement", browser.HTMLElement);
installGlobal("Node", browser.Node);
installGlobal("Event", browser.Event);
installGlobal("MouseEvent", browser.MouseEvent);
installGlobal("IS_REACT_ACT_ENVIRONMENT", true);
installGlobal("requestAnimationFrame", (callback: FrameRequestCallback) =>
  setTimeout(() => callback(0), 0),
);
installGlobal("cancelAnimationFrame", clearTimeout);

class FakeRecorder {
  static instances: FakeRecorder[] = [];
  static isTypeSupported() {
    return false;
  }

  mimeType = "audio/webm";
  state = "inactive";
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(_stream: MediaStream) {
    FakeRecorder.instances.push(this);
  }

  start() {
    this.state = "recording";
  }

  stop() {
    this.state = "inactive";
    this.ondataavailable?.({
      data: new Blob(["sample"], { type: "audio/webm" }),
    });
    this.onstop?.();
  }
}

class FakeAudio {
  static instances: FakeAudio[] = [];
  onended: (() => void) | null = null;
  onerror: (() => void) | null = null;

  constructor(_url: string) {
    FakeAudio.instances.push(this);
  }

  pause() {}

  async play() {}
}

installGlobal("MediaRecorder", FakeRecorder);
installGlobal("Audio", FakeAudio);
Object.defineProperty(browser.navigator, "mediaDevices", {
  configurable: true,
  value: {
    getUserMedia: async () => ({
      getTracks: () => [{ stop: () => undefined }],
    }),
  },
});

function json(body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status: 200,
    headers: { "content-type": "application/json" },
  });
}

async function flush(rounds = 6) {
  for (let index = 0; index < rounds; index += 1) {
    await act(async () => {
      await Promise.resolve();
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }
}

async function pressVoice(button: HTMLButtonElement) {
  Object.defineProperty(button, "setPointerCapture", {
    configurable: true,
    value: () => undefined,
  });
  const pointer = (type: string) => {
    const event = new browser.Event(type, { bubbles: true });
    Object.defineProperty(event, "pointerId", { value: 1 });
    button.dispatchEvent(event as unknown as Event);
  };
  await act(async () => pointer("pointerdown"));
  await flush();
  assert.match(button.textContent ?? "", /Release/);
  await act(async () => pointer("pointerup"));
  await flush();
}

test("live voice is opt in and releases its microphone on window blur", async () => {
  const { default: Home } = await import("../app/page");
  const originalFetch = globalThis.fetch;
  const originalContext = globalThis.AudioContext;
  const originalMediaDevices = (browser.navigator as unknown as Navigator).mediaDevices;
  const container = browser.document.createElement("div") as unknown as HTMLElement;
  browser.document.body.appendChild(container as unknown as never);
  browser.localStorage.clear();
  let requested = 0;
  let stopped = 0;
  let closed = 0;

  class SilentAudioContext {
    state = "running";
    async resume() {}
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createAnalyser() { return { fftSize: 0, getFloatTimeDomainData(samples: Float32Array) { samples.fill(0); } }; }
    async close() { closed += 1; }
  }
  installGlobal("AudioContext", SilentAudioContext);
  Object.defineProperty(browser.navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: async () => {
      requested += 1;
      return {
        getAudioTracks: () => [],
        getTracks: () => [{ removeEventListener() {}, stop() { stopped += 1; } }],
      };
    } },
  });
  globalThis.fetch = (input) => {
    const url = String(input);
    if (url === "/api/health") return Promise.resolve(json({ status: "healthy" }));
    if (url.startsWith("/api/conversations?")) return Promise.resolve(json({ items: [], total: 0 }));
    if (url.startsWith("/api/projects?")) return Promise.resolve(json({ items: [], total: 0 }));
    throw new Error(`unexpected request: ${url}`);
  };

  const root = createRoot(container);
  try {
    await act(async () => root.render(<Home />));
    await flush();
    const button = container.querySelector<HTMLButtonElement>('button[aria-pressed]');
    assert.ok(button);
    assert.equal(requested, 0);
    assert.equal(button.getAttribute("aria-pressed"), "false");

    await act(async () => button.click());
    await flush();
    assert.equal(requested, 1);
    assert.equal(button.getAttribute("aria-pressed"), "true");

    await act(async () => browser.dispatchEvent(new browser.Event("blur")));
    await flush();
    assert.equal(button.getAttribute("aria-pressed"), "false");
    assert.equal(stopped, 1);
    assert.equal(closed, 1);

    await act(async () => button.click());
    await flush();
    assert.equal(button.getAttribute("aria-pressed"), "true");
    const desk = container.querySelector<HTMLButtonElement>('button[title="Control Desk"]');
    assert.ok(desk);
    await act(async () => desk.click());
    await flush();
    assert.equal(stopped, 2);
    assert.equal(closed, 2);
    assert.equal(container.querySelector('button[aria-pressed]'), null);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    globalThis.fetch = originalFetch;
    installGlobal("AudioContext", originalContext);
    Object.defineProperty(browser.navigator, "mediaDevices", { configurable: true, value: originalMediaDevices });
  }
});

test("live voice offers a fresh capture after microphone disconnection", async () => {
  const { default: Home } = await import("../app/page");
  const originalFetch = globalThis.fetch;
  const originalContext = globalThis.AudioContext;
  const originalMediaDevices = (browser.navigator as unknown as Navigator).mediaDevices;
  const container = browser.document.createElement("div") as unknown as HTMLElement;
  browser.document.body.appendChild(container as unknown as never);
  browser.localStorage.clear();
  let requested = 0;
  let stopped = 0;
  let ended: (() => void) | undefined;

  class SilentAudioContext {
    state = "running";
    async resume() {}
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createAnalyser() { return { fftSize: 0, getFloatTimeDomainData(samples: Float32Array) { samples.fill(0); } }; }
    async close() {}
  }
  installGlobal("AudioContext", SilentAudioContext);
  Object.defineProperty(browser.navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: async () => {
      requested += 1;
      const track = {
        addEventListener(_name: string, callback: () => void) { ended = callback; },
        removeEventListener() {},
        stop() { stopped += 1; },
      };
      return { getAudioTracks: () => [track], getTracks: () => [track] };
    } },
  });
  globalThis.fetch = (input) => {
    const url = String(input);
    if (url === "/api/health") return Promise.resolve(json({ status: "healthy" }));
    if (url.startsWith("/api/conversations?")) return Promise.resolve(json({ items: [], total: 0 }));
    if (url.startsWith("/api/projects?")) return Promise.resolve(json({ items: [], total: 0 }));
    throw new Error(`unexpected request: ${url}`);
  };

  const root = createRoot(container);
  try {
    await act(async () => root.render(<Home />));
    await flush();
    const button = container.querySelector<HTMLButtonElement>('button[aria-pressed]');
    assert.ok(button);
    await act(async () => button.click());
    await flush();
    assert.equal(requested, 1);
    assert.equal(button.getAttribute("aria-pressed"), "true");
    assert.ok(ended);

    await act(async () => ended?.());
    await flush();
    assert.equal(stopped, 1);
    assert.equal(button.getAttribute("aria-pressed"), "false");
    assert.match(button.textContent ?? "", /Reconnect live voice/);
    assert.match(container.textContent ?? "", /Microphone disconnected/);

    await act(async () => button.click());
    await flush();
    assert.equal(requested, 2);
    assert.equal(button.getAttribute("aria-pressed"), "true");
    assert.doesNotMatch(container.textContent ?? "", /Microphone disconnected/);
    await act(async () => button.click());
    assert.equal(stopped, 2);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    globalThis.fetch = originalFetch;
    installGlobal("AudioContext", originalContext);
    Object.defineProperty(browser.navigator, "mediaDevices", { configurable: true, value: originalMediaDevices });
  }
});

test("live voice transcribes a spoken turn through the conversation endpoint", async () => {
  const { default: Home } = await import("../app/page");
  const originalFetch = globalThis.fetch;
  const originalContext = globalThis.AudioContext;
  const originalMediaDevices = (browser.navigator as unknown as Navigator).mediaDevices;
  const originalFrame = globalThis.requestAnimationFrame;
  const originalCancelFrame = globalThis.cancelAnimationFrame;
  const container = browser.document.createElement("div") as unknown as HTMLElement;
  browser.document.body.appendChild(container as unknown as never);
  browser.localStorage.clear();
  const frames: FrameRequestCallback[] = [];
  const meter = { level: 0 };
  let turns = 0;
  let stopped = 0;
  const messages: Record<string, unknown>[] = [];

  class MeteredAudioContext {
    state = "running";
    async resume() {}
    createMediaStreamSource() { return { connect() {}, disconnect() {} }; }
    createAnalyser() {
      return {
        fftSize: 0,
        getFloatTimeDomainData(samples: Float32Array) { samples.fill(meter.level); },
      };
    }
    async close() {}
  }
  installGlobal("AudioContext", MeteredAudioContext);
  installGlobal("requestAnimationFrame", (callback: FrameRequestCallback) => {
    frames.push(callback);
    return frames.length;
  });
  installGlobal("cancelAnimationFrame", () => undefined);
  Object.defineProperty(browser.navigator, "mediaDevices", {
    configurable: true,
    value: { getUserMedia: async () => ({
      getAudioTracks: () => [],
      getTracks: () => [{ removeEventListener() {}, stop() { stopped += 1; } }],
    }) },
  });
  globalThis.fetch = (input, init) => {
    const url = String(input);
    if (url === "/api/health") return Promise.resolve(json({ status: "healthy" }));
    if (url.startsWith("/api/conversations?")) return Promise.resolve(json({ items: [], total: 0 }));
    if (url === "/api/conversations" && init?.method === "POST") {
      return Promise.resolve(json({ id: "conversation-live", title: "Live" }));
    }
    if (url.startsWith("/api/conversations/conversation-live?")) {
      return Promise.resolve(json({ id: "conversation-live", title: "Live", turn_total: messages.length, turns: messages }));
    }
    if (url === "/api/voice/transcribe") return Promise.resolve(json({ text: "hello live" }));
    if (url === "/api/conversations/conversation-live/turns") {
      turns += 1;
      assert.equal(JSON.parse(String(init?.body)).text, "hello live");
      const turn = { id: `turn-${turns}`, user_content: "hello live", assistant_content: "hello back", core_task: null };
      messages.push(turn);
      return Promise.resolve(json(turn));
    }
    if (url === "/api/voice/synthesize") return new Promise<Response>(() => undefined);
    throw new Error(`unexpected request: ${url}`);
  };
  const root = createRoot(container);
  const tick = async (level: number, time: number) => {
    meter.level = level;
    const callback = frames.shift();
    assert.ok(callback);
    await act(async () => callback(time));
  };

  try {
    await act(async () => root.render(<Home />));
    await flush();
    const button = container.querySelector<HTMLButtonElement>('button[aria-pressed]');
    assert.ok(button);
    await act(async () => button.click());
    await flush();
    await tick(0.08, 100);
    await tick(0.08, 150);
    assert.match(container.textContent ?? "", /Stop live voice/);
    assert.equal(FakeRecorder.instances.at(-1)?.state, "recording", container.textContent ?? "");
    await tick(0.01, 200);
    await new Promise((resolve) => setTimeout(resolve, 850));
    await tick(0.01, 1_050);
    await flush();
    assert.equal(turns, 1, container.textContent ?? "");
    assert.equal(button.getAttribute("aria-pressed"), "true");
    await act(async () => button.click());
    assert.equal(stopped, 1);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    globalThis.fetch = originalFetch;
    installGlobal("AudioContext", originalContext);
    installGlobal("requestAnimationFrame", originalFrame);
    installGlobal("cancelAnimationFrame", originalCancelFrame);
    Object.defineProperty(browser.navigator, "mediaDevices", { configurable: true, value: originalMediaDevices });
  }
});

test("stale playback callbacks cannot affect the newer spoken reply", async () => {
  const { default: Home } = await import("../app/page");
  const originalFetch = globalThis.fetch;
  const container = browser.document.createElement("div") as unknown as HTMLElement;
  browser.document.body.appendChild(container as unknown as never);
  browser.localStorage.clear();

  const turns: Array<Record<string, unknown>> = [];
  const synthesis: Array<{
    signal: AbortSignal;
    reject: (reason: unknown) => void;
    resolve: (response: Response) => void;
  }> = [];

  globalThis.fetch = (input, init) => {
    const url = String(input);
    if (url === "/api/health") return Promise.resolve(json({ status: "healthy" }));
    if (url.startsWith("/api/conversations?")) {
      return Promise.resolve(json({ items: [], total: 0 }));
    }
    if (url === "/api/conversations" && init?.method === "POST") {
      return Promise.resolve(json({ id: "conversation-1", title: "Voice" }));
    }
    if (url.startsWith("/api/conversations/conversation-1?")) {
      return Promise.resolve(
        json({
          id: "conversation-1",
          title: "Voice",
          turn_total: turns.length,
          turns,
        }),
      );
    }
    if (url === "/api/conversations/conversation-1/turns") {
      const number = turns.length + 1;
      const turn = {
        id: `turn-${number}`,
        user_content: "hello",
        assistant_content: `reply ${number}`,
        core_task: null,
      };
      turns.push(turn);
      return Promise.resolve(json(turn));
    }
    if (url === "/api/voice/transcribe") {
      return Promise.resolve(json({ text: "hello" }));
    }
    if (url === "/api/voice/synthesize") {
      return new Promise<Response>((resolve, reject) => {
        synthesis.push({ signal: init?.signal as AbortSignal, reject, resolve });
      });
    }
    throw new Error(`unexpected request: ${url}`);
  };

  const root = createRoot(container);
  try {
    await act(async () => root.render(<Home />));
    await flush();
    const button = container.querySelector<HTMLButtonElement>('button[aria-label="Hold to talk to Zelo"]');
    assert.ok(button);

    await pressVoice(button);
    assert.equal(synthesis.length, 1);

    await pressVoice(button);
    assert.equal(synthesis.length, 2);
    assert.equal(synthesis[0].signal.aborted, true);
    assert.equal(synthesis[1].signal.aborted, false);

    await act(async () => {
      synthesis[0].reject(new DOMException("Aborted", "AbortError"));
    });
    await flush();
    assert.equal(
      synthesis[1].signal.aborted,
      false,
      "late cancellation of the first reply must leave the newer reply active",
    );

    await act(async () => {
      synthesis[1].resolve(
        new Response(new Blob(["RIFF"], { type: "audio/wav" }), {
          status: 200,
          headers: { "content-type": "audio/wav" },
        }),
      );
    });
    await flush();
    assert.equal(FakeAudio.instances.length, 1);

    await pressVoice(button);
    assert.equal(synthesis.length, 3);
    assert.equal(Boolean(container.querySelector(".error-banner")), false);

    act(() => FakeAudio.instances[0].onerror?.());
    await flush();
    assert.equal(
      Boolean(container.querySelector(".error-banner")),
      false,
      "an old audio error must not surface during a newer reply",
    );
    assert.equal(synthesis[2].signal.aborted, false);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    globalThis.fetch = originalFetch;
  }
});

test("late recorder callbacks leave a newer recording intact", async () => {
  const { default: Home } = await import("../app/page");
  const originalFetch = globalThis.fetch;
  const container = browser.document.createElement("div") as unknown as HTMLElement;
  browser.document.body.appendChild(container as unknown as never);
  browser.localStorage.clear();
  FakeRecorder.instances = [];
  const transcriptionBodies: Blob[] = [];

  globalThis.fetch = (input, init) => {
    const url = String(input);
    if (url === "/api/health") return Promise.resolve(json({ status: "healthy" }));
    if (url.startsWith("/api/conversations?")) {
      return Promise.resolve(json({ items: [], total: 0 }));
    }
    if (url === "/api/voice/transcribe") {
      transcriptionBodies.push(init?.body as Blob);
      return Promise.resolve(json({ text: "" }));
    }
    throw new Error(`unexpected request: ${url}`);
  };

  const root = createRoot(container);
  try {
    await act(async () => root.render(<Home />));
    await flush();
    const button = container.querySelector<HTMLButtonElement>('button[aria-label="Hold to talk to Zelo"]');
    assert.ok(button);
    Object.defineProperty(button, "setPointerCapture", {
      configurable: true,
      value: () => undefined,
    });
    const pointer = (type: string) => {
      const event = new browser.Event(type, { bubbles: true });
      Object.defineProperty(event, "pointerId", { value: 1 });
      button.dispatchEvent(event as unknown as Event);
    };

    await act(async () => pointer("pointerdown"));
    await flush();
    const oldRecorder = FakeRecorder.instances[0];
    assert.ok(oldRecorder);
    act(() => oldRecorder.onerror?.());
    await flush();

    await act(async () => pointer("pointerdown"));
    await flush();
    assert.equal(FakeRecorder.instances.length, 2);
    assert.match(button.textContent ?? "", /Release/);

    act(() => oldRecorder.onerror?.());
    await flush();
    assert.match(button.textContent ?? "", /Release/);

    act(() => oldRecorder.ondataavailable?.({ data: new Blob(["old"]) }));
    await act(async () => oldRecorder.onstop?.());
    await flush();
    assert.match(
      button.textContent ?? "",
      /Release/,
      "the newer recording must remain active after the old recorder stops",
    );

    await act(async () => pointer("pointerup"));
    await flush();
    assert.equal(transcriptionBodies.length, 1);
    assert.equal(await transcriptionBodies[0].text(), "sample");
  } finally {
    await act(async () => root.unmount());
    container.remove();
    globalThis.fetch = originalFetch;
  }
});

test("late transcription cancellation leaves a newer recording active", async () => {
  const { default: Home } = await import("../app/page");
  const originalFetch = globalThis.fetch;
  const container = browser.document.createElement("div") as unknown as HTMLElement;
  browser.document.body.appendChild(container as unknown as never);
  browser.localStorage.clear();
  FakeRecorder.instances = [];
  const transcriptions: Array<{
    signal: AbortSignal;
    reject: (reason: unknown) => void;
  }> = [];

  globalThis.fetch = (input, init) => {
    const url = String(input);
    if (url === "/api/health") return Promise.resolve(json({ status: "healthy" }));
    if (url.startsWith("/api/conversations?")) {
      return Promise.resolve(json({ items: [], total: 0 }));
    }
    if (url === "/api/voice/transcribe") {
      return new Promise<Response>((_resolve, reject) => {
        transcriptions.push({ signal: init?.signal as AbortSignal, reject });
      });
    }
    throw new Error(`unexpected request: ${url}`);
  };

  const root = createRoot(container);
  try {
    await act(async () => root.render(<Home />));
    await flush();
    const voiceButton = container.querySelector<HTMLButtonElement>('button[aria-label="Hold to talk to Zelo"]');
    const newButton = container.querySelector<HTMLButtonElement>(
      'button[aria-label="New conversation"]',
    );
    assert.ok(voiceButton);
    assert.ok(newButton);

    await pressVoice(voiceButton);
    assert.equal(transcriptions.length, 1);
    act(() => newButton.click());
    await flush();
    assert.equal(transcriptions[0].signal.aborted, true);

    Object.defineProperty(voiceButton, "setPointerCapture", {
      configurable: true,
      value: () => undefined,
    });
    const pointerDown = new browser.Event("pointerdown", { bubbles: true });
    Object.defineProperty(pointerDown, "pointerId", { value: 2 });
    await act(async () => voiceButton.dispatchEvent(pointerDown as unknown as Event));
    await flush();
    assert.match(voiceButton.textContent ?? "", /Release/);

    await act(async () => {
      transcriptions[0].reject(new Error("late transcription failure"));
    });
    await flush();
    assert.match(
      voiceButton.textContent ?? "",
      /Release/,
      "an old transcription must not reset the new recording",
    );
    assert.equal(Boolean(container.querySelector(".error-banner")), false);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    globalThis.fetch = originalFetch;
  }
});

test("keyboard hold records one voice turn without repeat starts", async () => {
  const { default: Home } = await import("../app/page");
  const originalFetch = globalThis.fetch;
  const container = browser.document.createElement("div") as unknown as HTMLElement;
  browser.document.body.appendChild(container as unknown as never);
  browser.localStorage.clear();
  FakeRecorder.instances = [];
  let transcriptions = 0;

  globalThis.fetch = (input) => {
    const url = String(input);
    if (url === "/api/health") return Promise.resolve(json({ status: "healthy" }));
    if (url.startsWith("/api/conversations?")) {
      return Promise.resolve(json({ items: [], total: 0 }));
    }
    if (url === "/api/voice/transcribe") {
      transcriptions += 1;
      return Promise.resolve(json({ text: "" }));
    }
    throw new Error(`unexpected request: ${url}`);
  };

  const root = createRoot(container);
  try {
    await act(async () => root.render(<Home />));
    await flush();
    const button = container.querySelector<HTMLButtonElement>('button[aria-label="Hold to talk to Zelo"]');
    assert.ok(button);
    button.focus();

    const key = (type: string, repeat = false, keyValue = " ") => {
      button.dispatchEvent(
        new browser.KeyboardEvent(type, {
          bubbles: true,
          cancelable: true,
          key: keyValue,
          repeat,
        }) as unknown as Event,
      );
    };
    await act(async () => key("keydown"));
    await flush();
    assert.match(button.textContent ?? "", /Release/);
    await act(async () => key("keydown", true));
    await flush();
    assert.equal(FakeRecorder.instances.length, 1);

    await act(async () => key("keyup"));
    await flush();
    assert.equal(transcriptions, 1);

    await act(async () => key("keydown"));
    await flush();
    assert.match(button.textContent ?? "", /Release/);
    act(() => browser.dispatchEvent(new browser.Event("blur")));
    await flush();
    assert.match(button.textContent ?? "", /Hold to talk/);
    assert.equal(transcriptions, 1, "window focus loss must discard audio");

    await act(async () => key("keydown"));
    await flush();
    assert.match(button.textContent ?? "", /Release/);
    const visibility = Object.getOwnPropertyDescriptor(browser.document, "visibilityState");
    Object.defineProperty(browser.document, "visibilityState", {
      configurable: true,
      value: "hidden",
    });
    try {
      act(() => browser.document.dispatchEvent(new browser.Event("visibilitychange")));
      await flush();
    } finally {
      if (visibility) Object.defineProperty(browser.document, "visibilityState", visibility);
      else Reflect.deleteProperty(browser.document, "visibilityState");
    }
    assert.match(button.textContent ?? "", /Hold to talk/);
    assert.equal(transcriptions, 1, "a hidden tab must discard audio");

    await act(async () => key("keydown"));
    await flush();
    assert.match(button.textContent ?? "", /Release/);
    act(() => button.blur());
    await flush();
    assert.match(button.textContent ?? "", /Hold to talk/);
    assert.equal(transcriptions, 1, "focus loss must discard the held recording");

    button.focus();
    await act(async () => key("keydown", false, "Enter"));
    await flush();
    assert.match(button.textContent ?? "", /Release/);
    await act(async () => key("keyup", false, "Enter"));
    await flush();
    assert.equal(transcriptions, 2);
  } finally {
    await act(async () => root.unmount());
    container.remove();
    globalThis.fetch = originalFetch;
  }
});
