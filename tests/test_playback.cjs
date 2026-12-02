const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { test } = require('node:test');
const vm = require('node:vm');

const appSource = fs.readFileSync(path.join(__dirname, '../src/frontend/app.js'), 'utf8');

function createPlayer(parts) {
  const scheduled = [];
  const played = [];
  const elements = new Map();
  const handlers = new Map();
  let resets = 0;
  function element(id) {
    if (!elements.has(id)) {
      elements.set(id, {
        value: '120',
        style: {},
        classList: { add() {}, remove() {} },
        setAttribute() {},
        addEventListener(event, handler) {
          handlers.set(id + ':' + event, handler);
        },
      });
    }
    return elements.get(id);
  }
  const transport = {
    state: 'stopped',
    bpm: {},
    schedule(callback, time) {
      scheduled.push({ callback, time });
      return scheduled.length;
    },
    cancel() { scheduled.length = 0; },
    start() { this.state = 'started'; },
    pause() { this.state = 'paused'; },
    stop() { this.state = 'stopped'; },
  };
  const context = vm.createContext({
    parts,
    played,
    cursor: { reset() { resets++; }, show() {} },
    console: { log() {} },
    document: { getElementById: element },
    fetch: async () => ({ ok: true, json: async () => ({ items: [] }) }),
    Tone: {
      start: async () => {},
      Transport: transport,
      Draw: { schedule(callback) { callback(); }, cancel() {} },
    },
  });
  vm.runInContext(appSource + '\npartPlayEvents = parts; osmd = { cursor }; piano = { triggerAttackRelease(names, length) { played.push([names.join(), length]); } }; updateTiming();', context);

  return {
    play: () => handlers.get('play-btn:click')(),
    pause: () => handlers.get('pause-btn:click')(),
    stop: () => handlers.get('stop-btn:click')({ type: 'click' }),
    setBpm: bpm => {
      element('bpm').value = String(bpm);
      handlers.get('bpm:input')();
    },
    scheduledEnd: () => scheduled.at(-1).time,
    firstNotes: () => {
      scheduled[0].callback();
      return Array.from(played, chord => Array.from(chord));
    },
    finish: () => scheduled.at(-1).callback(),
    progress: () => element('progress').textContent,
    tempo: () => transport.bpm.value,
    resets: () => resets,
  };
}

test('restarting after slowing the tempo uses the new duration for the end', async () => {
  const player = createPlayer([[{ tQ: 7, dQ: 1, midis: [60] }]]);
  await player.play();
  player.setBpm(60);
  player.stop();
  await player.play();
  assert.equal(player.tempo(), 60);
  assert.equal(player.scheduledEnd(), 8.2);
  assert.equal(player.progress(), '0.0s / 8.0s');
});

test('ending time includes a sustained note before the final onset', async () => {
  const player = createPlayer([
    [{ tQ: 3, dQ: 6, midis: [48] }, { tQ: 4, dQ: 1, midis: [60] }],
    [{ tQ: 6, dQ: 1, midis: [67] }],
  ]);
  await player.play();
  assert.equal(player.scheduledEnd(), 4.7);
});

test('tempo changes while paused take effect on the next fresh start', async () => {
  const player = createPlayer([[{ tQ: 7, dQ: 1, midis: [60] }]]);
  await player.play();
  player.pause();
  player.setBpm(60);
  await player.play();
  assert.equal(player.tempo(), 120);
  assert.equal(player.scheduledEnd(), 4.2);
  assert.equal(player.progress(), '0.0s / 4.0s');
  player.stop();
  await player.play();
  assert.equal(player.scheduledEnd(), 8.2);
});

test('natural ending shows the full duration and leaves the cursor at the end', async () => {
  const player = createPlayer([[{ tQ: 7, dQ: 1, midis: [60] }]]);
  await player.play();
  const resetsBeforeFinish = player.resets();
  player.finish();
  assert.equal(player.progress(), '4.0s / 4.0s');
  assert.equal(player.resets(), resetsBeforeFinish);
  player.stop();
  assert.equal(player.progress(), '0.0s / 4.0s');
});

test('different written lengths are played independently at the same onset', async () => {
  const player = createPlayer([[{ tQ: 0, dQ: 2, midis: [60, 67], noteDurations: [0.5, 2] }]]);
  await player.play();
  assert.deepEqual(player.firstNotes(), [['C4', 0.25], ['G4', 1]]);
});
