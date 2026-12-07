import { API_BASE, type VoiceRecordingState } from '../state.ts';

export interface TranscriptionStatus {
  ready: boolean;
  provider: string;
  model: string;
  max_file_size_mb: number;
}

export interface TranscribeResponse {
  text: string;
  provider: string;
  model: string;
  language?: string | null;
  duration_seconds?: number | null;
}

export interface VoiceSupportStatus {
  supported: boolean;
  reason: string | null;
}

export interface MediaTrackLike {
  stop(): void;
}

export interface MediaStreamLike {
  getTracks(): MediaTrackLike[];
}

export interface MediaRecorderLike {
  readonly mimeType: string;
  readonly state: string;
  ondataavailable: ((event: { data: Blob }) => void) | null;
  onstop: (() => void) | null;
  onerror: ((event: unknown) => void) | null;
  start(timeslice?: number): void;
  stop(): void;
}

export interface MediaRecorderConstructorLike {
  new (stream: MediaStreamLike, options?: { mimeType?: string }): MediaRecorderLike;
  isTypeSupported?: (mimeType: string) => boolean;
}

export interface VoiceEnvironment {
  isSecureContext: boolean;
  hostname: string;
  getUserMedia?: (constraints: { audio: boolean }) => Promise<MediaStreamLike>;
  MediaRecorderCtor?: MediaRecorderConstructorLike;
  fetchFn: typeof fetch;
  setIntervalFn: (fn: () => void, ms: number) => number;
  clearIntervalFn: (id: number) => void;
  apiBase: string;
}

export interface AudioRecorderCallbacks {
  onStateChange?: (state: VoiceRecordingState, error?: string | null) => void;
  onElapsed?: (seconds: number) => void;
  onTranscript?: (result: TranscribeResponse) => void;
}

export interface AudioRecorderOptions {
  maxDurationSeconds?: number;
  maxBytes?: number;
  callbacks?: AudioRecorderCallbacks;
  env?: Partial<VoiceEnvironment>;
}

const MIME_CANDIDATES = [
  'audio/webm;codecs=opus',
  'audio/webm',
  'audio/ogg;codecs=opus',
  'audio/mp4',
] as const;

export function getDefaultVoiceEnvironment(): VoiceEnvironment {
  const win = typeof window !== 'undefined' ? window : undefined;
  const nav = typeof navigator !== 'undefined' ? navigator : undefined;
  const mediaDevices = nav?.mediaDevices;
  const globalRec =
    typeof MediaRecorder !== 'undefined'
      ? (MediaRecorder as unknown as MediaRecorderConstructorLike)
      : undefined;

  return {
    isSecureContext: win ? Boolean(win.isSecureContext) : true,
    hostname: win?.location?.hostname ?? 'localhost',
    getUserMedia: mediaDevices?.getUserMedia
      ? (constraints) =>
          mediaDevices.getUserMedia(constraints) as unknown as Promise<MediaStreamLike>
      : undefined,
    MediaRecorderCtor: globalRec,
    fetchFn: (...args) => fetch(...args),
    setIntervalFn: (fn, ms) => globalThis.setInterval(fn, ms) as unknown as number,
    clearIntervalFn: (id) => globalThis.clearInterval(id),
    apiBase: API_BASE,
  };
}

export function getVoiceSupportStatus(envOverride?: Partial<VoiceEnvironment>): VoiceSupportStatus {
  const env = { ...getDefaultVoiceEnvironment(), ...envOverride };
  const isLocalhost = env.hostname === 'localhost' || env.hostname === '127.0.0.1';
  if (!env.isSecureContext && !isLocalhost) {
    return {
      supported: false,
      reason: 'Voice recording requires HTTPS or localhost.',
    };
  }
  if (!env.getUserMedia) {
    return {
      supported: false,
      reason: 'Microphone capture is not available in this browser.',
    };
  }
  if (!env.MediaRecorderCtor) {
    return {
      supported: false,
      reason: 'Audio recording (MediaRecorder) is not supported in this browser.',
    };
  }
  return { supported: true, reason: null };
}

export function pickSupportedAudioMimeType(
  MediaRecorderCtor?: MediaRecorderConstructorLike
): string {
  const ctor = MediaRecorderCtor ?? getDefaultVoiceEnvironment().MediaRecorderCtor;
  if (!ctor || typeof ctor.isTypeSupported !== 'function') {
    return '';
  }
  for (const candidate of MIME_CANDIDATES) {
    try {
      if (ctor.isTypeSupported(candidate)) {
        return candidate;
      }
    } catch {
      // Ignore probe errors on restricted browsers
    }
  }
  return '';
}

export function mimeTypeToExtension(mimeType: string): string {
  const base = (mimeType || '').split(';', 1)[0].trim().toLowerCase();
  if (base === 'audio/ogg' || base === 'application/ogg') return 'ogg';
  if (base === 'audio/mp4' || base === 'audio/m4a' || base === 'audio/x-m4a') return 'mp4';
  if (base === 'audio/wav' || base === 'audio/x-wav') return 'wav';
  if (base === 'audio/mpeg' || base === 'audio/mp3') return 'mp3';
  return 'webm';
}

export function formatElapsedSeconds(totalSeconds: number): string {
  const safe = Math.max(0, Math.floor(totalSeconds));
  const mins = Math.floor(safe / 60);
  const secs = safe % 60;
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
}

export function mergeTranscriptIntoDraft(existingDraft: string, transcript: string): string {
  const cleanTranscript = transcript.trim();
  if (!cleanTranscript) return existingDraft;
  if (!existingDraft) return cleanTranscript;
  return /\s$/.test(existingDraft)
    ? `${existingDraft}${cleanTranscript}`
    : `${existingDraft} ${cleanTranscript}`;
}

export function mapMicrophoneError(err: unknown): string {
  const name = err instanceof Error ? err.name : '';
  if (name === 'NotAllowedError' || name === 'PermissionDeniedError') {
    return 'Microphone permission denied. Allow microphone access in browser settings and try again.';
  }
  if (name === 'NotFoundError' || name === 'DevicesNotFoundError') {
    return 'No microphone device was found.';
  }
  if (name === 'NotReadableError' || name === 'TrackStartError') {
    return 'Microphone is busy or unavailable in another application.';
  }
  if (err instanceof Error && err.message) {
    return err.message;
  }
  return 'Unable to access microphone.';
}

export async function fetchTranscriptionStatus(
  apiBase = API_BASE,
  fetchFn: typeof fetch = fetch
): Promise<TranscriptionStatus> {
  const res = await fetchFn(`${apiBase}/transcription/status`, { cache: 'no-store' });
  if (!res.ok) {
    throw new Error(`HTTP ${res.status}`);
  }
  return (await res.json()) as TranscriptionStatus;
}

export async function transcribeAudio(
  blob: Blob,
  filename: string,
  signal: AbortSignal,
  apiBase = API_BASE,
  fetchFn: typeof fetch = fetch
): Promise<TranscribeResponse> {
  const form = new FormData();
  form.append('file', blob, filename);

  const res = await fetchFn(`${apiBase}/transcribe`, {
    method: 'POST',
    body: form,
    signal,
  });

  if (!res.ok) {
    let detail = `Transcription failed (${res.status})`;
    try {
      const payload = (await res.json()) as { detail?: unknown; message?: unknown };
      if (typeof payload.detail === 'string' && payload.detail.trim()) {
        detail = payload.detail.trim();
      } else if (typeof payload.message === 'string' && payload.message.trim()) {
        detail = payload.message.trim();
      }
    } catch {
      // Ignore non-JSON error body
    }
    throw new Error(detail);
  }

  return (await res.json()) as TranscribeResponse;
}

export class AudioRecorderController {
  private readonly maxDurationSeconds: number;
  private readonly maxBytes: number;
  private readonly callbacks: AudioRecorderCallbacks;
  private readonly env: VoiceEnvironment;

  private state: VoiceRecordingState = 'IDLE';
  private errorMessage: string | null = null;
  private opToken = 0;
  private activeStream: MediaStreamLike | null = null;
  private activeRecorder: MediaRecorderLike | null = null;
  private chunks: Blob[] = [];
  private totalBytes = 0;
  private elapsedSeconds = 0;
  private timerId: number | null = null;
  private uploadAbortController: AbortController | null = null;
  private finalizePromise: Promise<TranscribeResponse | null> | null = null;
  private stopResolver: ((blob: Blob | null) => void) | null = null;
  private disposed = false;

  constructor(options?: AudioRecorderOptions) {
    this.maxDurationSeconds = options?.maxDurationSeconds ?? 180;
    this.maxBytes = options?.maxBytes ?? 24 * 1024 * 1024;
    this.callbacks = options?.callbacks ?? {};
    this.env = { ...getDefaultVoiceEnvironment(), ...options?.env };
  }

  getState(): VoiceRecordingState {
    return this.state;
  }

  getError(): string | null {
    return this.errorMessage;
  }

  getElapsedSeconds(): number {
    return this.elapsedSeconds;
  }

  dismissError(): void {
    if (this.state === 'ERROR') {
      this.setState('IDLE', null);
    }
  }

  async start(): Promise<void> {
    if (this.disposed) return;
    if (this.state !== 'IDLE' && this.state !== 'ERROR') {
      return;
    }

    const support = getVoiceSupportStatus(this.env);
    if (!support.supported || !this.env.getUserMedia || !this.env.MediaRecorderCtor) {
      this.setState('ERROR', support.reason || 'Voice recording is unavailable.');
      return;
    }

    const token = ++this.opToken;
    this.errorMessage = null;
    this.elapsedSeconds = 0;
    this.chunks = [];
    this.totalBytes = 0;
    this.setState('REQUESTING_PERMISSION', null);

    let stream: MediaStreamLike;
    try {
      stream = await this.env.getUserMedia({ audio: true });
    } catch (err) {
      if (token !== this.opToken || this.disposed) {
        return;
      }
      this.setState('ERROR', mapMicrophoneError(err));
      return;
    }

    // Pending-permission cancellation check (getState() avoids stale TS narrowing across await)
    if (token !== this.opToken || this.disposed || this.getState() !== 'REQUESTING_PERMISSION') {
      this.stopStreamTracks(stream);
      return;
    }

    const mimeType = pickSupportedAudioMimeType(this.env.MediaRecorderCtor);
    let recorder: MediaRecorderLike;
    try {
      recorder = mimeType
        ? new this.env.MediaRecorderCtor(stream, { mimeType })
        : new this.env.MediaRecorderCtor(stream);
    } catch (err) {
      this.stopStreamTracks(stream);
      this.setState('ERROR', mapMicrophoneError(err));
      return;
    }

    this.activeStream = stream;
    this.activeRecorder = recorder;

    recorder.ondataavailable = (event: { data: Blob }) => {
      if (token !== this.opToken || this.disposed) return;
      if (!event.data || event.data.size <= 0) return;

      this.chunks.push(event.data);
      this.totalBytes += event.data.size;

      if (this.totalBytes >= this.maxBytes && this.state === 'RECORDING') {
        void this.stop();
      }
    };

    recorder.onerror = () => {
      if (token !== this.opToken || this.disposed) return;
      if (this.stopResolver) {
        const resolve = this.stopResolver;
        this.stopResolver = null;
        resolve(null);
      }
      this.cleanupRecordingResources();
      this.setState('ERROR', 'Audio recording failed unexpectedly.');
    };

    recorder.onstop = () => {
      const resolve = this.stopResolver;
      this.stopResolver = null;
      if (token !== this.opToken || this.disposed) {
        resolve?.(null);
        return;
      }
      const resolvedMime = recorder.mimeType || mimeType || 'audio/webm';
      const blob = new Blob(this.chunks, { type: resolvedMime });
      this.chunks = [];
      resolve?.(blob);
    };

    try {
      recorder.start(1000);
    } catch (err) {
      this.cleanupRecordingResources();
      this.setState('ERROR', mapMicrophoneError(err));
      return;
    }

    this.elapsedSeconds = 0;
    this.callbacks.onElapsed?.(0);
    this.setState('RECORDING', null);

    this.timerId = this.env.setIntervalFn(() => {
      if (token !== this.opToken || this.state !== 'RECORDING') return;
      this.elapsedSeconds += 1;
      this.callbacks.onElapsed?.(this.elapsedSeconds);
      if (this.elapsedSeconds >= this.maxDurationSeconds) {
        void this.stop();
      }
    }, 1000);
  }

  stop(): Promise<TranscribeResponse | null> {
    if (this.finalizePromise) {
      return this.finalizePromise;
    }
    if (this.state !== 'RECORDING' || !this.activeRecorder) {
      return Promise.resolve(null);
    }

    this.finalizePromise = this.runFinalizeAndTranscribe(this.opToken).finally(() => {
      this.finalizePromise = null;
    });
    return this.finalizePromise;
  }

  cancel(): void {
    this.opToken += 1;
    this.stopTimer();
    if (this.uploadAbortController) {
      this.uploadAbortController.abort();
      this.uploadAbortController = null;
    }
    if (this.stopResolver) {
      const resolve = this.stopResolver;
      this.stopResolver = null;
      resolve(null);
    }
    this.abortActiveRecorder();
    this.cleanupRecordingResources();
    this.elapsedSeconds = 0;
    this.callbacks.onElapsed?.(0);
    if (!this.disposed) {
      this.setState('IDLE', null);
    }
  }

  dispose(): void {
    this.disposed = true;
    this.cancel();
    this.state = 'IDLE';
  }

  private async runFinalizeAndTranscribe(token: number): Promise<TranscribeResponse | null> {
    const recorder = this.activeRecorder;
    if (!recorder) return null;

    this.stopTimer();
    this.setState('FINALIZING', null);

    const blob = await new Promise<Blob | null>((resolve) => {
      this.stopResolver = resolve;
      try {
        if (recorder.state !== 'inactive') {
          recorder.stop();
        } else {
          const resolvedMime = recorder.mimeType || 'audio/webm';
          const fallbackBlob = new Blob(this.chunks, { type: resolvedMime });
          this.chunks = [];
          this.stopResolver = null;
          resolve(fallbackBlob);
        }
      } catch {
        this.stopResolver = null;
        resolve(null);
      }
    });

    this.cleanupRecordingResources();

    if (token !== this.opToken || this.disposed) {
      return null;
    }

    if (!blob || blob.size === 0) {
      this.setState('ERROR', 'No audio was captured. Please try speaking again.');
      return null;
    }

    const ext = mimeTypeToExtension(blob.type);
    const filename = `voice-recording.${ext}`;
    const abortController = new AbortController();
    this.uploadAbortController = abortController;
    this.setState('TRANSCRIBING', null);

    try {
      const result = await transcribeAudio(
        blob,
        filename,
        abortController.signal,
        this.env.apiBase,
        this.env.fetchFn
      );
      if (token !== this.opToken || this.disposed) {
        return null;
      }
      this.elapsedSeconds = 0;
      this.callbacks.onElapsed?.(0);
      this.setState('IDLE', null);
      this.callbacks.onTranscript?.(result);
      return result;
    } catch (err) {
      const isAbort =
        abortController.signal.aborted ||
        (err instanceof DOMException && err.name === 'AbortError');
      if (isAbort || token !== this.opToken || this.disposed) {
        return null;
      }
      const message =
        err instanceof Error && err.message
          ? err.message
          : 'Unable to transcribe audio.';
      this.setState('ERROR', message);
      return null;
    } finally {
      if (this.uploadAbortController === abortController) {
        this.uploadAbortController = null;
      }
    }
  }

  private setState(nextState: VoiceRecordingState, error: string | null): void {
    this.state = nextState;
    this.errorMessage = error;
    this.callbacks.onStateChange?.(nextState, error);
  }

  private stopTimer(): void {
    if (this.timerId !== null) {
      this.env.clearIntervalFn(this.timerId);
      this.timerId = null;
    }
  }

  private abortActiveRecorder(): void {
    const recorder = this.activeRecorder;
    if (!recorder) return;
    recorder.ondataavailable = null;
    recorder.onstop = null;
    recorder.onerror = null;
    try {
      if (recorder.state !== 'inactive') {
        recorder.stop();
      }
    } catch {
      // Ignore cleanup errors
    }
  }

  private stopStreamTracks(stream: MediaStreamLike | null): void {
    if (!stream) return;
    try {
      for (const track of stream.getTracks()) {
        track.stop();
      }
    } catch {
      // Ignore track stop errors
    }
  }

  private cleanupRecordingResources(): void {
    this.stopTimer();
    this.activeRecorder = null;
    this.stopStreamTracks(this.activeStream);
    this.activeStream = null;
    this.chunks = [];
    this.totalBytes = 0;
  }
}
