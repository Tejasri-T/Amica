import assert from 'node:assert/strict';
import test from 'node:test';

import {
  AudioRecorderController,
  formatElapsedSeconds,
  getVoiceSupportStatus,
  mergeTranscriptIntoDraft,
  mimeTypeToExtension,
  pickSupportedAudioMimeType,
  type MediaRecorderConstructorLike,
  type MediaRecorderLike,
  type MediaStreamLike,
} from './transcription.ts';
import {
  VOICE_AUTO_SEND_STORAGE_KEY,
  setVoiceAutoSend,
  state,
  type VoiceRecordingState,
} from '../state.ts';

class FakeTrack {
  stopped = false;
  stop(): void {
    this.stopped = true;
  }
}

class FakeMediaStream implements MediaStreamLike {
  tracks = [new FakeTrack(), new FakeTrack()];
  getTracks(): FakeTrack[] {
    return this.tracks;
  }
  get allStopped(): boolean {
    return this.tracks.every((t) => t.stopped);
  }
}

class FakeMediaRecorder implements MediaRecorderLike {
  static instances: FakeMediaRecorder[] = [];
  static supportedMimes = new Set(['audio/webm;codecs=opus', 'audio/webm']);
  static autoEmitStop = true;

  readonly mimeType: string;
  state = 'inactive';
  ondataavailable: ((event: { data: Blob }) => void) | null = null;
  onstop: (() => void) | null = null;
  onerror: ((event: unknown) => void) | null = null;
  stream: MediaStreamLike;
  timeslice: number | undefined;

  constructor(stream: MediaStreamLike, options?: { mimeType?: string }) {
    this.stream = stream;
    this.mimeType = options?.mimeType || 'audio/webm';
    FakeMediaRecorder.instances.push(this);
  }

  static isTypeSupported(mimeType: string): boolean {
    return FakeMediaRecorder.supportedMimes.has(mimeType);
  }

  start(timeslice?: number): void {
    this.timeslice = timeslice;
    this.state = 'recording';
  }

  stop(): void {
    this.state = 'inactive';
    if (FakeMediaRecorder.autoEmitStop) {
      queueMicrotask(() => {
        this.ondataavailable?.({ data: new Blob(['final-chunk'], { type: this.mimeType }) });
        this.onstop?.();
      });
    }
  }

  emitChunk(text: string): void {
    this.ondataavailable?.({ data: new Blob([text], { type: this.mimeType }) });
  }

  emitStop(): void {
    this.onstop?.();
  }
}

function createFakeTimers() {
  let nextId = 1;
  const active = new Map<number, () => void>();
  return {
    active,
    setIntervalFn: (fn: () => void, _ms: number) => {
      const id = nextId++;
      active.set(id, fn);
      return id;
    },
    clearIntervalFn: (id: number) => {
      active.delete(id);
    },
    tick: () => {
      for (const fn of [...active.values()]) fn();
    },
  };
}

test('helper utilities format time, select MIME type, and preserve draft text', () => {
  assert.equal(formatElapsedSeconds(0), '00:00');
  assert.equal(formatElapsedSeconds(65), '01:05');

  assert.equal(
    pickSupportedAudioMimeType(FakeMediaRecorder as unknown as MediaRecorderConstructorLike),
    'audio/webm;codecs=opus'
  );
  assert.equal(mimeTypeToExtension('audio/webm;codecs=opus'), 'webm');
  assert.equal(mimeTypeToExtension('audio/ogg;codecs=opus'), 'ogg');
  assert.equal(mimeTypeToExtension('audio/mp4'), 'mp4');

  assert.equal(mergeTranscriptIntoDraft('', 'Hello Amica'), 'Hello Amica');
  assert.equal(mergeTranscriptIntoDraft('Buy', 'milk and eggs'), 'Buy milk and eggs');
  assert.equal(mergeTranscriptIntoDraft('Buy ', 'milk and eggs'), 'Buy milk and eggs');
  assert.equal(mergeTranscriptIntoDraft('Draft', '   '), 'Draft');
});

test('localStorage persistence updates voiceAutoSend state', () => {
  const store = new Map<string, string>();
  const prevStorage = (globalThis as { localStorage?: Storage }).localStorage;
  (globalThis as { localStorage: Partial<Storage> }).localStorage = {
    getItem: (k: string) => store.get(k) ?? null,
    setItem: (k: string, v: string) => {
      store.set(k, v);
    },
  };

  try {
    setVoiceAutoSend(true);
    assert.equal(state.voiceAutoSend, true);
    assert.equal(store.get(VOICE_AUTO_SEND_STORAGE_KEY), 'true');

    setVoiceAutoSend(false);
    assert.equal(state.voiceAutoSend, false);
    assert.equal(store.get(VOICE_AUTO_SEND_STORAGE_KEY), 'false');
  } finally {
    if (prevStorage) {
      (globalThis as { localStorage: Storage }).localStorage = prevStorage;
    }
  }
});

test('getVoiceSupportStatus enforces secure context and browser APIs', () => {
  const insecure = getVoiceSupportStatus({
    isSecureContext: false,
    hostname: 'example.com',
    getUserMedia: async () => new FakeMediaStream(),
    MediaRecorderCtor: FakeMediaRecorder as unknown as MediaRecorderConstructorLike,
  });
  assert.equal(insecure.supported, false);

  const localhost = getVoiceSupportStatus({
    isSecureContext: false,
    hostname: 'localhost',
    getUserMedia: async () => new FakeMediaStream(),
    MediaRecorderCtor: FakeMediaRecorder as unknown as MediaRecorderConstructorLike,
  });
  assert.equal(localhost.supported, true);
});

test('permission denied moves to ERROR and dismissError/start recovers to IDLE', async () => {
  const states: Array<{ state: VoiceRecordingState; err: string | null | undefined }> = [];
  const controller = new AudioRecorderController({
    callbacks: {
      onStateChange: (s, err) => states.push({ state: s, err }),
    },
    env: {
      isSecureContext: true,
      getUserMedia: async () => {
        const err = new Error('Denied');
        err.name = 'NotAllowedError';
        throw err;
      },
      MediaRecorderCtor: FakeMediaRecorder as unknown as MediaRecorderConstructorLike,
    },
  });

  await controller.start();
  assert.equal(controller.getState(), 'ERROR');
  assert.match(controller.getError() || '', /permission denied/i);

  controller.dismissError();
  assert.equal(controller.getState(), 'IDLE');
  assert.equal(controller.getError(), null);
  assert.deepEqual(
    states.map((s) => s.state),
    ['REQUESTING_PERMISSION', 'ERROR', 'IDLE']
  );
});

test('pending-permission cancellation stops and discards stream when getUserMedia resolves late', async () => {
  const stream = new FakeMediaStream();
  let resolveStream!: (s: MediaStreamLike) => void;
  const timers = createFakeTimers();

  const controller = new AudioRecorderController({
    env: {
      isSecureContext: true,
      getUserMedia: () =>
        new Promise<MediaStreamLike>((resolve) => {
          resolveStream = resolve;
        }),
      MediaRecorderCtor: FakeMediaRecorder as unknown as MediaRecorderConstructorLike,
      setIntervalFn: timers.setIntervalFn,
      clearIntervalFn: timers.clearIntervalFn,
    },
  });

  const startPromise = controller.start();
  assert.equal(controller.getState(), 'REQUESTING_PERMISSION');

  controller.cancel();
  assert.equal(controller.getState(), 'IDLE');

  resolveStream(stream);
  await startPromise;

  assert.equal(controller.getState(), 'IDLE');
  assert.equal(stream.allStopped, true);
});

test('stop waits for MediaRecorder stop event before building Blob and uploading', async () => {
  FakeMediaRecorder.instances = [];
  FakeMediaRecorder.autoEmitStop = false;
  const stream = new FakeMediaStream();
  const timers = createFakeTimers();
  const fetchCalls: string[] = [];
  const states: VoiceRecordingState[] = [];
  let deliveredText: string | null = null;

  const controller = new AudioRecorderController({
    callbacks: {
      onStateChange: (s) => states.push(s),
      onTranscript: (res) => {
        deliveredText = res.text;
      },
    },
    env: {
      isSecureContext: true,
      getUserMedia: async () => stream,
      MediaRecorderCtor: FakeMediaRecorder as unknown as MediaRecorderConstructorLike,
      setIntervalFn: timers.setIntervalFn,
      clearIntervalFn: timers.clearIntervalFn,
      fetchFn: (async (url: string | URL | Request) => {
        fetchCalls.push(String(url));
        return new Response(
          JSON.stringify({
            text: 'Create task buy groceries',
            provider: 'groq',
            model: 'whisper-large-v3-turbo',
          }),
          { status: 200, headers: { 'Content-Type': 'application/json' } }
        );
      }) as typeof fetch,
    },
  });

  try {
    await controller.start();
    assert.equal(controller.getState(), 'RECORDING');
    const recorder = FakeMediaRecorder.instances[0];
    recorder.emitChunk('part-1');

    const stopPromise = controller.stop();
    assert.equal(controller.getState(), 'FINALIZING');
    assert.equal(fetchCalls.length, 0);

    recorder.emitChunk('part-2');
    recorder.emitStop();

    const result = await stopPromise;
    assert.equal(result?.text, 'Create task buy groceries');
    assert.equal(deliveredText, 'Create task buy groceries');
    assert.equal(controller.getState(), 'IDLE');
    assert.equal(stream.allStopped, true);
    assert.equal(timers.active.size, 0);
    assert.deepEqual(states, [
      'REQUESTING_PERMISSION',
      'RECORDING',
      'FINALIZING',
      'TRANSCRIBING',
      'IDLE',
    ]);
  } finally {
    FakeMediaRecorder.autoEmitStop = true;
  }
});

test('cancel during RECORDING discards chunks without uploading and cancel during TRANSCRIBING aborts fetch', async () => {
  FakeMediaRecorder.instances = [];
  FakeMediaRecorder.autoEmitStop = true;
  const stream1 = new FakeMediaStream();
  const timers = createFakeTimers();
  let uploadCount = 0;

  const controller1 = new AudioRecorderController({
    env: {
      isSecureContext: true,
      getUserMedia: async () => stream1,
      MediaRecorderCtor: FakeMediaRecorder as unknown as MediaRecorderConstructorLike,
      setIntervalFn: timers.setIntervalFn,
      clearIntervalFn: timers.clearIntervalFn,
      fetchFn: (async () => {
        uploadCount += 1;
        return new Response('{}', { status: 200 });
      }) as typeof fetch,
    },
  });

  await controller1.start();
  controller1.cancel();
  assert.equal(controller1.getState(), 'IDLE');
  assert.equal(stream1.allStopped, true);
  assert.equal(uploadCount, 0);

  // Cancel during TRANSCRIBING aborts fetch without entering ERROR
  const stream2 = new FakeMediaStream();
  let capturedSignal: AbortSignal | undefined;
  let signalAborted = false;

  const controller2 = new AudioRecorderController({
    env: {
      isSecureContext: true,
      getUserMedia: async () => stream2,
      MediaRecorderCtor: FakeMediaRecorder as unknown as MediaRecorderConstructorLike,
      setIntervalFn: timers.setIntervalFn,
      clearIntervalFn: timers.clearIntervalFn,
      fetchFn: ((_url: string | URL | Request, init?: RequestInit) => {
        capturedSignal = init?.signal ?? undefined;
        return new Promise<Response>((_resolve, reject) => {
          capturedSignal?.addEventListener('abort', () => {
            signalAborted = true;
            const err = new Error('Aborted');
            err.name = 'AbortError';
            reject(err);
          });
        });
      }) as typeof fetch,
    },
  });

  await controller2.start();
  const stopPromise = controller2.stop();
  // Wait microtasks so MediaRecorder stop finishes and fetch starts
  await new Promise((r) => setTimeout(r, 10));
  assert.equal(controller2.getState(), 'TRANSCRIBING');

  controller2.cancel();
  const res = await stopPromise;
  assert.equal(res, null);
  assert.equal(signalAborted, true);
  assert.equal(controller2.getState(), 'IDLE');
});

test('dispose cleans up stream tracks and interval timers', async () => {
  FakeMediaRecorder.instances = [];
  FakeMediaRecorder.autoEmitStop = true;
  const stream = new FakeMediaStream();
  const timers = createFakeTimers();

  const controller = new AudioRecorderController({
    env: {
      isSecureContext: true,
      getUserMedia: async () => stream,
      MediaRecorderCtor: FakeMediaRecorder as unknown as MediaRecorderConstructorLike,
      setIntervalFn: timers.setIntervalFn,
      clearIntervalFn: timers.clearIntervalFn,
    },
  });

  await controller.start();
  assert.equal(timers.active.size, 1);
  assert.equal(stream.allStopped, false);

  controller.dispose();
  assert.equal(timers.active.size, 0);
  assert.equal(stream.allStopped, true);
  assert.equal(controller.getState(), 'IDLE');
});
