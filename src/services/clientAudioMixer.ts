/**
 * Shared client-side audio mixing & asset URL resolution utilities.
 * Used by both WebCodecs GPU renderer and FFmpeg WASM renderer for parity with server renders.
 */

export interface MixedAudioData {
  channelData: Float32Array[];
  sampleRate: number;
  numberOfChannels: number;
}

export interface ClientAudioMixOptions {
  baseAudio: MixedAudioData | null;
  duration: number;
  originalAudioVolume?: number; // 0 - 200 (%)
  bgmEnabled?: boolean;
  bgmUrl?: string;
  bgmVolume?: number; // 0 - 100 (%)
  bgmStartOffset?: number; // seconds
  hookSfxEnabled?: boolean;
  hookSfxUrl?: string;
  hookSfxVolume?: number; // 0 - 150 (%)
}

/**
 * Resolves a server filesystem path or relative URL into a browser-fetchable API URL.
 */
export function resolveMediaAssetUrl(
  pathOrUrl: string | undefined | null,
  kind: 'audio' | 'watermark'
): string | undefined {
  const raw = (pathOrUrl || '').trim();
  if (!raw) return undefined;
  if (
    raw.startsWith('http://') ||
    raw.startsWith('https://') ||
    raw.startsWith('blob:') ||
    raw.startsWith('data:') ||
    raw.startsWith('/api/')
  ) {
    return raw;
  }
  const parts = raw.split(/[/\\]/);
  const fileName = parts[parts.length - 1];
  if (!fileName) return undefined;
  return kind === 'audio'
    ? `/api/audio/${encodeURIComponent(fileName)}`
    : `/api/watermark/${encodeURIComponent(fileName)}`;
}

async function fetchAndDecodeAudio(url: string, audioCtx: AudioContext): Promise<AudioBuffer | null> {
  try {
    const res = await fetch(url);
    if (!res.ok) return null;
    const buf = await res.arrayBuffer();
    if (!buf || buf.byteLength === 0) return null;
    return await audioCtx.decodeAudioData(buf);
  } catch (err) {
    console.warn(`[ClientAudioMixer] Failed to fetch/decode audio from ${url}:`, err);
    return null;
  }
}

/**
 * Mixes original clip audio, looped BGM, and Hook SFX at t=0 using OfflineAudioContext.
 */
export async function mixClientAudioTracks(options: ClientAudioMixOptions): Promise<MixedAudioData | null> {
  const {
    baseAudio,
    duration,
    originalAudioVolume = 100,
    bgmEnabled = false,
    bgmUrl,
    bgmVolume = 25,
    bgmStartOffset = 0,
    hookSfxEnabled = false,
    hookSfxUrl,
    hookSfxVolume = 100,
  } = options;

  const resolvedBgmUrl = bgmEnabled ? resolveMediaAssetUrl(bgmUrl, 'audio') : undefined;
  const resolvedHookUrl = hookSfxEnabled ? resolveMediaAssetUrl(hookSfxUrl, 'audio') : undefined;

  const origGainVal = Math.max(0, Math.min(2.0, originalAudioVolume / 100));
  const bgmGainVal = Math.max(0, Math.min(1.0, bgmVolume / 100));
  const hookGainVal = Math.max(0, Math.min(1.5, hookSfxVolume / 100));

  const needsBgm = Boolean(resolvedBgmUrl && bgmGainVal > 0);
  const needsHook = Boolean(resolvedHookUrl && hookGainVal > 0);

  // Fast path: no extra tracks and original volume is 100%
  if (!needsBgm && !needsHook && Math.abs(origGainVal - 1.0) < 0.01) {
    return baseAudio;
  }

  if (!baseAudio && !needsBgm && !needsHook) {
    return null;
  }

  const AudioContextClass = window.AudioContext || (window as any).webkitAudioContext;
  if (!AudioContextClass) {
    return baseAudio;
  }

  const sampleRate = baseAudio?.sampleRate || 44100;
  const numChannels = baseAudio?.numberOfChannels || 2;
  const safeDuration = Math.max(0.5, duration);
  const totalFrames = Math.max(1, Math.round(safeDuration * sampleRate));

  const decodeCtx = new AudioContextClass();
  try {
    const [bgmBuffer, hookBuffer] = await Promise.all([
      needsBgm && resolvedBgmUrl ? fetchAndDecodeAudio(resolvedBgmUrl, decodeCtx) : Promise.resolve(null),
      needsHook && resolvedHookUrl ? fetchAndDecodeAudio(resolvedHookUrl, decodeCtx) : Promise.resolve(null),
    ]);

    // If neither extra track loaded and volume is 100%, return baseAudio directly
    if (!bgmBuffer && !hookBuffer && Math.abs(origGainVal - 1.0) < 0.01) {
      return baseAudio;
    }

    const offlineCtx = new OfflineAudioContext(numChannels, totalFrames, sampleRate);

    // 1. Original Audio
    if (baseAudio && baseAudio.channelData.length > 0 && baseAudio.channelData[0].length > 0 && origGainVal > 0) {
      const origLen = baseAudio.channelData[0].length;
      const origBuf = offlineCtx.createBuffer(baseAudio.numberOfChannels, origLen, baseAudio.sampleRate);
      for (let ch = 0; ch < baseAudio.numberOfChannels; ch++) {
        origBuf.copyToChannel(new Float32Array(baseAudio.channelData[ch]), ch);
      }
      const origSrc = offlineCtx.createBufferSource();
      origSrc.buffer = origBuf;
      const origGain = offlineCtx.createGain();
      origGain.gain.value = origGainVal;
      origSrc.connect(origGain);
      origGain.connect(offlineCtx.destination);
      origSrc.start(0);
    }

    // 2. Background Music (looped from bgmStartOffset)
    if (bgmBuffer && bgmBuffer.duration > 0.05 && bgmGainVal > 0) {
      const bgmSrc = offlineCtx.createBufferSource();
      bgmSrc.buffer = bgmBuffer;
      bgmSrc.loop = true;
      bgmSrc.loopStart = 0;
      bgmSrc.loopEnd = bgmBuffer.duration;
      const safeOffset = Math.max(0, bgmStartOffset) % bgmBuffer.duration;

      const bgmGain = offlineCtx.createGain();
      bgmGain.gain.value = bgmGainVal;
      bgmSrc.connect(bgmGain);
      bgmGain.connect(offlineCtx.destination);
      bgmSrc.start(0, safeOffset);
    }

    // 3. Hook SFX at t = 0
    if (hookBuffer && hookBuffer.duration > 0.01 && hookGainVal > 0) {
      const hookSrc = offlineCtx.createBufferSource();
      hookSrc.buffer = hookBuffer;
      const hookGain = offlineCtx.createGain();
      hookGain.gain.value = hookGainVal;
      hookSrc.connect(hookGain);
      hookGain.connect(offlineCtx.destination);
      hookSrc.start(0);
    }

    const rendered = await offlineCtx.startRendering();
    const channels: Float32Array[] = [];
    for (let ch = 0; ch < numChannels; ch++) {
      const data = rendered.getChannelData(ch);
      // Soft-clamp samples to [-1, 1] to prevent digital clipping
      for (let s = 0; s < data.length; s++) {
        if (data[s] > 1.0) data[s] = 1.0;
        else if (data[s] < -1.0) data[s] = -1.0;
      }
      channels.push(data);
    }

    return {
      channelData: channels,
      sampleRate,
      numberOfChannels: numChannels,
    };
  } catch (err) {
    console.warn('[ClientAudioMixer] Audio mix failed, falling back to base audio:', err);
    return baseAudio;
  } finally {
    try {
      await decodeCtx.close();
    } catch {
      // ignore
    }
  }
}

/**
 * Encodes MixedAudioData into a standard 16-bit PCM WAV byte array for FFmpeg WASM.
 */
export function encodeAudioDataToWav(audioData: MixedAudioData): Uint8Array {
  const numChannels = audioData.numberOfChannels;
  const sampleRate = audioData.sampleRate;
  const numFrames = audioData.channelData[0]?.length || 0;
  const bytesPerSample = 2;
  const dataSize = numFrames * numChannels * bytesPerSample;
  const buffer = new ArrayBuffer(44 + dataSize);
  const view = new DataView(buffer);

  const writeString = (offset: number, str: string) => {
    for (let i = 0; i < str.length; i++) {
      view.setUint8(offset + i, str.charCodeAt(i));
    }
  };

  writeString(0, 'RIFF');
  view.setUint32(4, 36 + dataSize, true);
  writeString(8, 'WAVE');
  writeString(12, 'fmt ');
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, numChannels, true);
  view.setUint32(24, sampleRate, true);
  view.setUint32(28, sampleRate * numChannels * bytesPerSample, true);
  view.setUint16(32, numChannels * bytesPerSample, true);
  view.setUint16(34, 16, true);
  writeString(36, 'data');
  view.setUint32(40, dataSize, true);

  let offset = 44;
  for (let i = 0; i < numFrames; i++) {
    for (let ch = 0; ch < numChannels; ch++) {
      const sample = Math.max(-1, Math.min(1, audioData.channelData[ch][i] || 0));
      view.setInt16(offset, sample < 0 ? sample * 0x8000 : sample * 0x7fff, true);
      offset += 2;
    }
  }

  return new Uint8Array(buffer);
}
