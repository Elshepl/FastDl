import { ALL_FORMATS, AudioBufferSink, CanvasSink, EncodedPacketSink, Input, UrlSource } from "mediabunny";

const AUDIO_TIMESTAMP_TOLERANCE = .012;

function joinAudio(context, items, length) {
  const first = items[0];
  if (items.length === 1) return first;
  const { numberOfChannels, sampleRate } = first.buffer;
  const buffer = context.createBuffer(numberOfChannels, length, sampleRate);
  let offset = 0;
  for (const item of items) {
    for (let channel = 0; channel < numberOfChannels; channel++) {
      buffer.copyToChannel(item.buffer.getChannelData(channel), channel, offset);
    }
    offset += item.buffer.length;
  }
  return { buffer, timestamp: first.timestamp };
}

async function* groupAudio(context, frames) {
  let group = [];
  let length = 0;
  for await (const item of frames) {
    const first = group[0];
    if (first && (
      first.buffer.sampleRate !== item.buffer.sampleRate
      || first.buffer.numberOfChannels !== item.buffer.numberOfChannels
      || Math.abs(item.timestamp - first.timestamp - length / first.buffer.sampleRate) > AUDIO_TIMESTAMP_TOLERANCE
    )) {
      yield joinAudio(context, group, length);
      group = [];
      length = 0;
    }
    group.push(item);
    length += item.buffer.length;
    if (length >= item.buffer.sampleRate * .24) {
      yield joinAudio(context, group, length);
      group = [];
      length = 0;
    }
  }
  if (group.length) yield joinAudio(context, group, length);
}

export async function createFilePlayback(url, canvas, hooks, signal, options = {}) {
  const input = new Input({
    formats: ALL_FORMATS,
    source: new UrlSource(url, { maxCacheSize: 16 * 1024 * 1024, getRetryDelay: count => count < 2 ? .4 : null }),
  });
  const dispose = () => input.dispose();
  signal.addEventListener("abort", dispose, { once: true });
  let video, tracks, start, end, size;
  try {
    video = await input.getPrimaryVideoTrack();
    if (!video) throw new Error("Video track unavailable.");
    if (options.prepareVideo) await options.prepareVideo(video);
    if (!(await video.canDecode())) throw new Error("Video decoder unavailable.");
    tracks = await Promise.all((await input.getAudioTracks()).map(async track => {
      try {
        return {
          track, supported: await track.canDecode(), language: await track.getLanguageCode(),
          name: await track.getName(), codec: await track.getCodec(),
        };
      } catch {
        return { track, supported: false };
      }
    }));
    start = await input.getFirstTimestamp();
    end = await input.getDurationFromMetadata() ?? await input.computeDuration();
    size = [await video.getDisplayWidth(), await video.getDisplayHeight()];
    if (!(end > start) || !size.every(value => value > 0)) throw new Error("Video metadata unavailable.");
    canvas.width = size[0];
    canvas.height = size[1];
  } catch (error) {
    dispose();
    throw error;
  }
  const draw = canvas.getContext("2d", { alpha: false });
  const frames = new CanvasSink(video, { poolSize: 4 });
  const duration = end - start;
  let audioContext;
  let gain;
  let audioIndex = tracks.findIndex(track => track.supported || track.codec === "aac");
  let position = 0;
  let running = null;
  let revision = 0;
  let volume = 1;
  function time() {
    if (!running) return position;
    const elapsed = running.audioAnchor !== null && audioContext?.state === "running"
      ? audioContext.currentTime - running.audioAnchor
      : performance.now() / 1000 - running.anchor;
    return Math.min(duration, running.position + Math.max(0, elapsed));
  }

  function drawFrame(frame) {
    draw.drawImage(frame.canvas, 0, 0, canvas.width, canvas.height);
  }

  function stop() {
    position = time();
    revision++;
    const previous = running;
    running = null;
    if (!previous) return;
    cancelAnimationFrame(previous.animation);
    for (const source of previous.sources) source.stop();
    previous.video.return().catch(() => {});
    previous.audio?.return().catch(() => {});
    previous.audioAbort.abort();
  }

  async function still(at) {
    const current = revision;
    const frame = await frames.getCanvas(start + at);
    if (frame && revision === current && !signal.aborted) drawFrame(frame);
  }

  function scheduleAudio(playback, item) {
    if (audioContext?.state !== "running" || !gain) return;
    const now = audioContext.currentTime;
    playback.audioAnchor ??= now + playback.anchor - performance.now() / 1000;
    const expected = playback.audioAnchor + item.timestamp - start - playback.position;
    const previousEnd = playback.audioEnd;
    const continuous = previousEnd !== null && Math.abs(expected - previousEnd) <= AUDIO_TIMESTAMP_TOLERANCE;
    const when = continuous ? previousEnd : expected;
    const offset = Math.max(0, playback.audioAnchor - when, now + .004 - when, (previousEnd ?? when) - when);
    if (offset >= item.buffer.duration) return;
    const playingAt = when + offset;
    const source = audioContext.createBufferSource();
    source.buffer = item.buffer;
    let fade;
    if (!continuous || offset > 0) {
      fade = audioContext.createGain();
      fade.gain.setValueAtTime(0, playingAt);
      fade.gain.linearRampToValueAtTime(1, playingAt + Math.min(.004, (item.buffer.duration - offset) / 2));
      source.connect(fade);
      fade.connect(gain);
    } else source.connect(gain);
    playback.sources.add(source);
    source.onended = () => { source.disconnect(); fade?.disconnect(); playback.sources.delete(source); };
    source.start(playingAt, offset);
    playback.audioEnd = when + item.buffer.duration;
  }

  async function fill(playback, producer) {
    const audio = producer === "audio";
    const iterator = playback[producer];
    let result;
    try {
      do {
        if (audio && playback.firstAudio) {
          const waiting = playback.firstAudio;
          playback.firstAudio = null;
          const first = await waiting;
          if (first.error) throw first.error;
          result = first.result;
        } else result = await iterator.next();
        if (running !== playback) return;
        if (result.done) break;
        if (audio) scheduleAudio(playback, result.value);
        else playback.nextFrame = result.value;
      } while (audio && result.value.timestamp - start + result.value.buffer.duration < time() + 2);
    } catch (error) {
      if (!audio) throw error;
      if (running === playback) await recoverSound(playback, error);
      return;
    } finally {
      playback.pending.delete(producer);
    }
    if (result?.done) playback.finished.add(producer);
    else if (audio) playback.audioUntil = result.value.timestamp - start + result.value.buffer.duration;
  }

  async function* readAudioFrames(track, at, audioSignal, software) {
    if (!software) {
      yield* new AudioBufferSink(track).buffers(at);
      return;
    }
    const config = await track.getDecoderConfig();
    if (!config?.description) throw new Error("Missing AAC configuration.");
    const { decodeAacPackets } = await import("/static/fastdl_player_aac.js?v=1");
    const packets = new EncodedPacketSink(track);
    const first = await packets.getPacket(at);
    if (!first || audioSignal.aborted) return;
    yield* decodeAacPackets(config, packets.packets(first), audioContext, audioSignal);
  }

  function audioFrames(track, at, audioSignal, software) {
    return groupAudio(audioContext, readAudioFrames(track, at, audioSignal, software));
  }

  function useSoftwareSound(track) {
    return track?.codec === "aac" && (options.softwareAac || !track.supported || track.softwareAac);
  }

  async function recoverSound(playback, error) {
    const track = tracks[audioIndex];
    if (track?.codec === "aac" && !useSoftwareSound(track)) {
      track.softwareAac = true;
      const queuedUntil = playback.audioAnchor !== null && playback.audioEnd !== null
        ? playback.position + playback.audioEnd - playback.audioAnchor : time();
      playback.audio = audioFrames(track.track, start + Math.max(time(), queuedUntil), playback.audioAbort.signal, true);
      playback.audioUntil = time();
      return;
    }
    playback.audio = null;
    hooks.audioError?.(error);
  }

  function frame(playback) {
    if (running !== playback) return;
    const now = time();
    if (playback.nextFrame && playback.nextFrame.timestamp - start <= now + .025) {
      drawFrame(playback.nextFrame);
      playback.nextFrame = null;
    }
    if (Math.abs(now - playback.lastReported) >= .05 || now >= duration) {
      hooks.time(now);
      playback.lastReported = now;
    }
    if (now >= duration) {
      stop();
      hooks.paused();
      return;
    }
    const request = producer => {
      if (!playback[producer] || playback.pending.has(producer) || playback.finished.has(producer)) return;
      playback.pending.add(producer);
      fill(playback, producer).catch(error => {
        if (running === playback) { stop(); hooks.paused(); hooks.error(error); }
      });
    };
    if (!playback.nextFrame) request("video");
    if (playback.audioUntil < now + 1.25) request("audio");
    playback.animation = requestAnimationFrame(() => frame(playback));
  }

  async function play() {
    if (running || signal.aborted) return;
    if (position >= duration) position = 0;
    if (!audioContext) {
      try {
        audioContext = options.getAudioContext?.();
        if (audioContext) {
          gain = audioContext.createGain();
          gain.gain.value = volume;
          gain.connect(audioContext.destination);
          audioContext.resume().catch(() => {});
        }
      } catch (error) { hooks.audioError?.(error); }
    }
    const current = ++revision;
    const track = tracks[audioIndex];
    const at = start + position;
    const video = frames.canvases(at);
    const audioAbort = new AbortController();
    const cancelAudio = () => audioAbort.abort();
    signal.addEventListener("abort", cancelAudio, { once: true });
    audioAbort.signal.addEventListener("abort", () => signal.removeEventListener("abort", cancelAudio), { once: true });
    const audio = track && audioContext ? audioFrames(track.track, at, audioAbort.signal, useSoftwareSound(track)) : null;
    const firstAudio = audio?.next().then(result => ({ result }), error => ({ error }));
    try {
      const first = await video.next();
      if (firstAudio) {
        let deadline;
        await Promise.race([firstAudio, new Promise(resolve => { deadline = setTimeout(resolve, 160); })]);
        clearTimeout(deadline);
      }
      if (current !== revision || signal.aborted) {
        audioAbort.abort();
        audio?.return().catch(() => {});
        await video.return();
        return;
      }
      if (first.done) throw new Error("No video frames are available at this position.");
      const delay = .065;
      running = {
        position, anchor: performance.now() / 1000 + delay,
        audioAnchor: audioContext?.state === "running" ? audioContext.currentTime + delay : null,
        audioEnd: null, lastReported: -1,
        video, nextFrame: first.value,
        audio, firstAudio,
        audioAbort, pending: new Set(), finished: new Set(), sources: new Set(), audioUntil: 0,
      };
      hooks.playing();
      frame(running);
    } catch (error) {
      audioAbort.abort();
      audio?.return().catch(() => {});
      await video.return();
      throw error;
    }
  }

  function close() {
    stop();
    dispose();
    gain?.disconnect();
  }
  signal.addEventListener("abort", close, { once: true });
  return {
    tracks, audioIndex, duration, time, play,
    pause: () => { stop(); hooks.paused(); },
    async seek(at, preview = true) {
      const playing = Boolean(running);
      stop();
      position = Math.max(0, Math.min(duration, at));
      hooks.time(position);
      if (playing && position < duration) await play();
      else { hooks.paused(); if (preview) await still(position); }
    },
    async sound(index) {
      const playing = Boolean(running);
      stop();
      audioIndex = index;
      if (playing) await play();
    },
    setVolume(value) { volume = value; if (gain) gain.gain.value = value; },
    close,
    still: () => still(0),
  };
}
