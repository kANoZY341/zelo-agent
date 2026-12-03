export type VoiceActivityOptions = {
  threshold: number;
  speechMs: number;
  silenceMs: number;
  maxUtteranceMs: number;
};

export class VoiceActivityDetector {
  private speechStart: number | null = null;
  private utteranceStart: number | null = null;
  private silenceStart: number | null = null;

  constructor(private readonly options: VoiceActivityOptions) {}

  sample(level: number, timeMs: number): "start" | "stop" | null {
    if (this.utteranceStart !== null) {
      if (timeMs - this.utteranceStart >= this.options.maxUtteranceMs) {
        this.reset();
        return "stop";
      }
      if (level >= this.options.threshold) {
        this.silenceStart = null;
      } else {
        this.silenceStart ??= timeMs;
        if (timeMs - this.silenceStart >= this.options.silenceMs) {
          this.reset();
          return "stop";
        }
      }
      return null;
    }

    if (level >= this.options.threshold) {
      this.speechStart ??= timeMs;
      if (timeMs - this.speechStart >= this.options.speechMs) {
        this.utteranceStart = timeMs;
        this.speechStart = null;
        return "start";
      }
    } else {
      this.speechStart = null;
    }
    return null;
  }

  reset(): void {
    this.speechStart = null;
    this.utteranceStart = null;
    this.silenceStart = null;
  }
}
