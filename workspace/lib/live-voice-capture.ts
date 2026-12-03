import { VoiceActivityDetector } from "./live-voice-activity";

export type LiveVoiceCaptureOptions = {
  detector: VoiceActivityDetector;
  now: () => number;
  onSpeechStart: () => void;
  onSpeechEnd?: () => void;
  onAudio: (blob: Blob) => Promise<void>;
  onError: (message: string) => void;
};

export class LiveVoiceCapture {
  private active = false;
  private processing = false;
  private stream: MediaStream | null = null;
  private context: AudioContext | null = null;
  private source: MediaStreamAudioSourceNode | null = null;
  private analyser: AnalyserNode | null = null;
  private recorder: MediaRecorder | null = null;
  private chunks: Blob[] = [];
  private audioBytes = 0;
  private frame: number | null = null;
  private readonly samples = new Float32Array(2048);

  constructor(private readonly options: LiveVoiceCaptureOptions) {}

  async start(): Promise<void> {
    if (this.active) return;
    this.active = true;
    try {
      // Start WebAudio while the Start button's user activation is still live.
      const context = new AudioContext();
      this.context = context;
      const resumeResult = context.resume().then(() => null, (error: unknown) => error);
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: true },
      });
      if (!this.active) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      this.stream = stream;
      const resumeError = await resumeResult;
      if (!this.active) return;
      if (resumeError || context.state !== "running") {
        throw resumeError ?? new Error("voice_audio_context_suspended");
      }
      for (const track of stream.getAudioTracks()) {
        track.addEventListener("ended", this.onTrackEnded, { once: true });
      }
      const source = context.createMediaStreamSource(stream);
      const analyser = context.createAnalyser();
      analyser.fftSize = this.samples.length;
      source.connect(analyser);
      this.source = source;
      this.analyser = analyser;
      this.frame = requestAnimationFrame(this.monitor);
    } catch (error) {
      this.stop();
      throw error;
    }
  }

  private readonly monitor = () => {
    if (!this.active || !this.analyser) return;
    if (!this.processing) {
      this.analyser.getFloatTimeDomainData(this.samples);
      let sum = 0;
      for (const sample of this.samples) sum += sample * sample;
      const level = Math.sqrt(sum / this.samples.length);
      const event = this.options.detector.sample(level, this.options.now());
      if (event === "start") this.startRecording();
      if (event === "stop") this.stopRecording();
    }
    this.frame = requestAnimationFrame(this.monitor);
  };

  private readonly onTrackEnded = () => {
    if (!this.active) return;
    this.stop();
    this.options.onError("voice_microphone_disconnected");
  };

  private startRecording(): void {
    if (!this.stream || this.recorder) return;
    let recorder: MediaRecorder;
    try {
      const types = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
      const mimeType = types.find((type) => MediaRecorder.isTypeSupported(type));
      recorder = mimeType
        ? new MediaRecorder(this.stream, { mimeType })
        : new MediaRecorder(this.stream);
    } catch {
      this.options.onError("voice_recording_failed");
      this.stop();
      return;
    }
    this.options.onSpeechStart();
    this.recorder = recorder;
    this.chunks = [];
    this.audioBytes = 0;
    recorder.ondataavailable = (event) => {
      if (this.recorder !== recorder) return;
      this.audioBytes += event.data.size;
      if (this.audioBytes > 12 * 1024 * 1024) {
        this.options.onError("voice_audio_too_large");
        this.stop();
        return;
      }
      if (event.data.size) this.chunks.push(event.data);
    };
    recorder.onerror = () => {
      if (this.recorder !== recorder) return;
      this.options.onError("voice_recording_failed");
      this.stop();
    };
    recorder.onstop = async () => {
      if (this.recorder !== recorder) return;
      this.recorder = null;
      if (!this.active) return;
      this.options.onSpeechEnd?.();
      const blob = new Blob(this.chunks, { type: recorder.mimeType || "audio/webm" });
      this.chunks = [];
      try {
        if (blob.size) await this.options.onAudio(blob);
      } catch {
        this.options.onError("voice_processing_failed");
      } finally {
        this.processing = false;
        this.options.detector.reset();
      }
    };
    try {
      recorder.start(250);
    } catch {
      this.options.onError("voice_recording_failed");
      this.stop();
    }
  }

  private stopRecording(): void {
    if (this.recorder?.state !== "recording") return;
    this.processing = true;
    try {
      this.recorder.stop();
    } catch {
      this.stop();
      this.options.onError("voice_recording_failed");
    }
  }

  stop(): void {
    this.active = false;
    this.processing = false;
    this.options.detector.reset();
    if (this.frame !== null) cancelAnimationFrame(this.frame);
    this.frame = null;
    const recorder = this.recorder;
    this.recorder = null;
    if (recorder?.state === "recording") {
      try {
        recorder.stop();
      } catch {
        // A failed recorder must not keep the microphone or audio context open.
      }
    }
    this.source?.disconnect();
    this.source = null;
    this.analyser = null;
    this.stream?.getTracks().forEach((track) => {
      track.removeEventListener("ended", this.onTrackEnded);
      track.stop();
    });
    this.stream = null;
    if (this.context) void this.context.close();
    this.context = null;
    this.chunks = [];
  }
}
