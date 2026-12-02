const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../webui/index.html'), 'utf8');
const script = [...html.matchAll(/<script\b[^>]*>([\s\S]*?)<\/script>/gi)]
  .map(match => match[1]).find(code => code.includes('function doRenderOrCancel('));

function setup() {
  const nodes = new Map(), requests = [], actions = [], blobs = new Map(), revoked = [];
  let nextUrl = 0;
  function node() {
    const events = {}, classes = new Set();
    return {
      value: '', style: {setProperty() {}}, dataset: {}, children: [], textContent: '', paused: true,
      currentTime: 0, duration: NaN, readyState: 0,
      classList: {
        add: name => classes.add(name), remove: name => classes.delete(name),
        contains: name => classes.has(name),
        toggle: (name, on) => on ? classes.add(name) : classes.delete(name)
      },
      set innerHTML(value) { this.children = []; this.markup = value; },
      set src(value) { this.url = value; this.currentTime = 0; this.readyState = 0; },
      get src() { return this.url; },
      addEventListener(name, fn) { events[name] = fn; },
      emit(name) { return events[name]?.call(this); },
      setAttribute(name, value) { this[name] = String(value); },
      removeAttribute(name) { if (name === 'src') delete this.url; else delete this[name]; },
      appendChild(child) { this.children.push(child); },
      querySelector() { return node(); },
      querySelectorAll() { return []; },
      focus() {}, load() {},
      pause() { this.paused = true; },
      async play() { this.paused = false; this.onplay?.(); },
      metadata(duration) { this.readyState = 1; this.duration = duration; this.onloadedmetadata?.(); }
    };
  }
  const element = id => {
    if (!nodes.has(id)) nodes.set(id, node());
    return nodes.get(id);
  };
  const modes = ['60', '0', 'short'].map(sec => Object.assign(node(), {getAttribute: () => sec}));
  const context = {
    document: {
      querySelector: element, querySelectorAll: sel => sel === '#modeSeg button' ? modes : [],
      createElement: node, addEventListener() {}
    },
    maibot: {
      query(name, args) { return new Promise((resolve, reject) => requests.push({name, args: {...args}, resolve, reject})); },
      action(name, args) { actions.push({name, ...args}); return Promise.resolve({ok: true, job_id: 'submitted'}); }
    },
    URL: {
      createObjectURL(blob) { const url = `blob:test-${++nextUrl}`; blobs.set(url, blob); return url; },
      revokeObjectURL(url) { revoked.push(url); }
    },
    Blob, atob, setTimeout: () => 1, clearTimeout() {}, console
  };
  context.window = context;
  vm.runInNewContext(script.replace(/\binit\(\);\s*\}\)\(\);\s*$/, `
    window.api = {S, renderParams, loadCompletedJob, paintApiUpdate, maybePromptApiUpgradeConflict, checkApiUpdateRemote, source(value){ localSource = value; }};
  })();`), context);
  assert.ok(context.api);
  element('#song').value = '一首歌';
  element('#tuningStart').value = '0';
  element('#tuningSeconds').value = '10';
  element('#comparisonStart').value = '0';
  element('#comparisonSeconds').value = '10';
  const calls = name => requests.filter(r => r.name === name);
  const payload = () => JSON.parse(actions.at(-1).payload);
  const render = () => element('#btnRender').emit('click');
  const load = (id = 'job', meta = {}) => context.api.loadCompletedJob({id, meta});
  return {element, modes, actions, calls, payload, render, load, api: context.api, blobs, revoked, maibot: context.maibot};
}

function flush() { return new Promise(resolve => setImmediate(resolve)); }
const clip = (start, seconds, tracks, metrics) => ({ok: true, start, seconds, tracks, metrics});
const audio = (value, chunk = 0, chunks = 1) => ({audio: Buffer.from(value).toString('base64'), chunk, chunks, content_type: 'audio/wav', size_kb: 1});

async function loadRegular(ui, id = 'job', meta = {}, parts = 1) {
  ui.load(id, meta);
  ui.calls('voiceInfo').at(-1).resolve({parts});
  ui.calls('audio').at(-1).resolve(audio('normal'));
  await flush();
}

function pitchEditor(ui, target = ui.api.S.draft) {
  const container = ui.element('#playParams');
  const select = ui.element('#mockPitchMode');
  const slider = ui.element('#mockPitchSlider');
  const manual = ui.element('#mockManualPitch');
  const badge = ui.element('#mockPitchBadge');
  slider.style.setProperty = () => {};
  const children = {
    'select[data-input="pitch_mode"]': select,
    'input[data-input="pitch"]': slider,
    '[data-manual-pitch]': manual,
    '[data-badge="pitch"]': badge
  };
  container.querySelector = selector => children[selector] || null;
  container.querySelectorAll = () => [];
  ui.api.renderParams(target, container, null, {compact: true});
  function choose(mode) { select.value = mode; select.emit('change'); }
  function slide(pitch) { slider.value = String(pitch); slider.emit('input'); }
  return {container, select, slider, manual, choose, slide};
}

test('the workbench has one pitch editor and an explicit sync-to-chat action', () => {
  const ui = setup();
  const editor = pitchEditor(ui);
  assert.doesNotMatch(html, /id="tuningPitch(?:Mode|Field)?"/);
  assert.equal((editor.container.markup.match(/data-input="pitch_mode"/g) || []).length, 1);
  assert.doesNotMatch(editor.container.markup, /data-input="auto_pitch"|沿用草稿/);
  assert.match(editor.container.markup, /data-manual-pitch hidden/);
  assert.match(html, /id="btnApplyToRoute"[^>]*>同步到群聊/);
  assert.match(html, /完整链路 · 推荐验收/);
  assert.match(html, /先截取片段再分离，且不走完整整曲人声提纯链路/);
});

test('60-second and full previews derive explicit pitch mode from the existing voice draft', () => {
  for (const [i, seconds] of [60, 0].entries()) {
    const ui = setup();
    ui.api.S.draft = {pitch: -3, auto_pitch: false};
    ui.modes[i].emit('click');
    ui.render();
    assert.equal(ui.payload().preview_seconds, seconds);
    assert.equal('tuning_start' in ui.payload(), false);
    assert.deepEqual(ui.payload().voice, {pitch: -3, auto_pitch: false, pitch_mode: 'manual'});
  }
});

test('short-phrase preview sends the manual setting from the shared editor without saving', () => {
  const ui = setup();
  ui.api.S.draft = {model: 'm', pitch: 0, auto_pitch: true};
  const editor = pitchEditor(ui);
  editor.choose('manual');
  editor.slide(-4);
  ui.api.source({id: 'upload', name: '原唱.wav'});
  ui.element('#song').value = '';
  ui.modes[2].emit('click');
  ui.element('#tuningStart').value = '2.345';
  ui.element('#tuningSeconds').value = '15';
  ui.element('#tuningOctaveRepair').value = 'conservative';
  ui.element('#tuningMixProfile').value = 'soft';
  ui.render();
  assert.deepEqual(ui.payload(), {
    song: '原唱.wav', upload_id: 'upload', source_hint: 'auto', tuning_start: 2.345, preview_seconds: 15,
    voice: {model: 'm', pitch: -4, auto_pitch: false, pitch_mode: 'manual', octave_repair: 'conservative', mix_profile: 'soft'}
  });
  assert.deepEqual(ui.api.S.draft, {model: 'm', pitch: -4, auto_pitch: false});
  assert.deepEqual(ui.actions.map(action => action.name), ['preview']);
  ui.element('#btnApplyToRoute').emit('click');
  assert.deepEqual(ui.payload(), {
    model: 'm', pitch: -4, auto_pitch: false, pitch_mode: 'manual',
    octave_repair: 'conservative', mix_profile: 'soft'
  });
  assert.equal(ui.actions.at(-1).name, 'save');
});

test('one editor switches modes, shows the manual slider only when needed and remembers its value', () => {
  for (const mode of ['auto', 'original', 'manual']) {
    const ui = setup();
    ui.api.S.draft = {pitch: 7, auto_pitch: false};
    const editor = pitchEditor(ui);
    editor.choose('original');
    editor.choose(mode);
    assert.equal(editor.manual.hidden, mode !== 'manual');
    assert.equal(editor.slider.disabled, mode !== 'manual');
    ui.modes[2].emit('click');
    ui.render();
    const payload = ui.payload();
    assert.equal(payload.tuning_start, 0);
    assert.equal(payload.voice.pitch_mode, mode);
    assert.equal(payload.voice.auto_pitch, mode === 'auto');
    assert.equal(payload.voice.pitch, mode === 'manual' ? 7 : 0);
    assert.equal('mix_profile' in payload.voice, false);
    assert.equal('octave_repair' in payload.voice, false);
  }
});

test('older presets keep nonzero manual priority, and manual zero renders as original', () => {
  for (const [draft, mode] of [
    [{pitch: -2, auto_pitch: true}, 'manual'], [{pitch: 0, auto_pitch: false}, 'original'],
    [{pitch: 0, auto_pitch: true}, 'auto']
  ]) {
    const ui = setup();
    ui.api.S.draft = draft;
    const editor = pitchEditor(ui);
    assert.match(editor.container.markup, new RegExp('value="' + mode + '" selected'));
    ui.render();
    assert.deepEqual(ui.payload().voice, {pitch: draft.pitch, auto_pitch: mode === 'auto', pitch_mode: mode});
  }
});

test('invalid short windows and manual offsets never submit a job', () => {
  const ui = setup();
  ui.modes[2].emit('click');
  for (const [id, value] of [['#tuningStart', '-1'], ['#tuningStart', '3600.001'], ['#tuningSeconds', '4'], ['#tuningSeconds', '6.5'], ['#tuningSeconds', '16']]) {
    const field = ui.element(id), old = field.value;
    field.value = value;
    ui.render();
    field.value = old;
  }
  ui.api.S.draft = {pitch: 13, auto_pitch: false};
  ui.render();
  assert.equal(ui.actions.length, 0);
});

test('comparison is explicit, shows available tracks and metrics as text, and seeks on switch', async () => {
  const ui = setup();
  const marker = '<img src=x onerror=alert(1)>';
  await loadRegular(ui, 'first', {
    pitch: -4, inst_pitch: 0, requested_pitch_mode: 'manual', cache_stage: 'dry', rvc_backend: 'rvc', origin_label: marker,
    pitch_diagnostics: {
      f0_summary: {inference: {frames: 300, voiced_frames: 220, median_hz: 146.5, p95_hz: 265}},
      model_f0_profile_source: 'checkpoint_calibration',
      octave_repair: {mode: 'conservative', inference: {status: 'applied', changed_frames: 0, continuity_candidates: 9}},
      future: [marker]
    }
  });
  assert.equal(ui.calls('comparison').length, 0);
  assert.match(ui.element('#jobTuningMeta').textContent, /-4.*0.*干声复用.*rvc/);
  const diagnostics = ui.element('#jobTuningMeta').textContent;
  assert.match(diagnostics, /F0 推理：总帧数 300.*有声帧数 220.*中位频率 \(Hz\) 146\.5.*P95 \(Hz\) 265/);
  assert.match(diagnostics, /音域档案：模型校准档/);
  assert.match(diagnostics, /八度修复：保守诊断.*状态 已应用.*修复帧数 0.*连续性候选 9/);
  assert.ok(diagnostics.includes(marker));
  assert.ok(ui.element('#comparisonSource').textContent.includes(marker));
  assert.equal(ui.element('#jobTuningMeta').markup, undefined);
  assert.equal(ui.element('#jobTuningDetails').open, false);
  assert.ok(ui.element('#jobTuningSummary').children.length >= 3);
  const regular = ui.element('#player'), regularUrl = regular.src;
  ui.element('#comparisonStart').value = '2.125';
  ui.element('#comparisonSeconds').value = '8';
  ui.element('#btnLoadComparison').emit('click');
  await flush();
  assert.deepEqual(ui.calls('comparison')[0].args, {job_id: 'first', start_ms: 2125, seconds: 8});
  ui.calls('comparison')[0].resolve(clip(2.125, 7, {
    input: {state: 'ready', true_peak_dbtp: -1.3}, dry: {extra: marker}, mix: {available: false},
    separated: {state: 'unavailable'}, unexpected: {}
  }, {
    mix: {lufs_i: -15.4}, mix_mono: {lufs_i: -16}, qq: {lufs_i: -18.1}, qq_soft: {lufs_i: -19}, span: 7
  }));
  await flush();
  const [input, dry] = ui.element('#comparisonTracks').children;
  assert.deepEqual(ui.element('#comparisonTracks').children.map(button => button.textContent), ['输入音频', '转换干声']);
  assert.match(ui.element('#comparisonStatus').textContent, /2\.125.*7/);
  const metrics = ui.element('#comparisonMetricsText').textContent;
  assert.match(metrics, /输入音频对比片段.*真峰值 \(dBTP\) -1\.3/);
  assert.match(metrics, /整段成品 ·.*-15\.4/);
  assert.match(metrics, /整段成品（单声道）.*-16/);
  assert.match(metrics, /QQ 编码片段.*-18\.1/);
  assert.match(metrics, /QQ 柔和编码片段.*-19/);
  assert.match(ui.element('#comparisonMetricsText').textContent, /span.*7/);
  assert.ok(ui.element('#comparisonMetricsText').textContent.includes(marker));
  assert.equal(ui.calls('comparisonAudio').length, 0);
  input.emit('click');
  await flush();
  const chunks = () => ui.calls('comparisonAudio');
  assert.deepEqual(chunks()[0].args, {job_id: 'first', start_ms: 2125, seconds: 8, track: 'input', chunk: 0});
  chunks()[0].resolve(audio('one', 0, 2));
  await flush();
  assert.equal(chunks()[1].args.chunk, 1);
  chunks()[1].resolve(audio('two', 1, 2));
  await flush();
  const player = ui.element('#comparisonAudio');
  const inputUrl = player.src;
  assert.equal(await ui.blobs.get(inputUrl).text(), 'onetwo');
  assert.equal(ui.blobs.get(inputUrl).type, 'audio/wav');
  player.metadata(7);
  assert.equal(player.paused, false);
  assert.equal(regular.paused, true);
  assert.equal(regular.src, regularUrl);
  player.currentTime = 3.2;
  player.pause();
  dry.emit('click');
  await flush();
  chunks()[2].resolve(audio('dry'));
  await flush();
  player.metadata(6);
  assert.equal(player.currentTime, 3.2);
  assert.equal(player.paused, true);
  assert.ok(ui.revoked.includes(inputUrl));

  player.currentTime = 5;
  await player.play();
  input.emit('click');
  await flush();
  chunks()[3].resolve(audio('shorter input'));
  await flush();
  player.metadata(4);
  assert.equal(player.currentTime, 3.99);
  assert.equal(player.paused, false);
});

test('both window inputs reject out-of-range values before RPC and accept the inclusive limits', async () => {
  const ui = setup();
  await loadRegular(ui);
  const compare = ui.element('#btnLoadComparison');
  for (const [id, value] of [['#comparisonStart', '-0.01'], ['#comparisonStart', '3600.001'], ['#comparisonSeconds', '4'], ['#comparisonSeconds', '5.5'], ['#comparisonSeconds', '16']]) {
    const field = ui.element(id), old = field.value;
    field.value = value;
    compare.emit('click');
    field.value = old;
  }
  await flush();
  assert.equal(ui.calls('comparison').length, 0);
  ui.element('#comparisonStart').value = '3600';
  ui.element('#comparisonSeconds').value = '5';
  compare.emit('click');
  await flush();
  assert.deepEqual(ui.calls('comparison')[0].args, {job_id: 'job', start_ms: 3600000, seconds: 5});
  ui.calls('comparison')[0].resolve({ok: false, error: '片段超出作品'});
  await flush();
  assert.match(ui.element('#comparisonStatus').textContent, /片段超出作品/);
  ui.modes[2].emit('click');
  ui.element('#tuningStart').value = '3600';
  ui.element('#tuningSeconds').value = '5';
  ui.render();
  assert.equal(ui.payload().tuning_start, 3600);
  assert.equal(ui.payload().preview_seconds, 5);
});

test('replacement windows, tracks, and jobs ignore late replies without overlapping comparison RPCs', async () => {
  const ui = setup();
  await loadRegular(ui);
  const compare = ui.element('#btnLoadComparison');
  compare.emit('click');
  await flush();
  const oldWindow = ui.calls('comparison')[0];
  ui.element('#comparisonStart').value = '4';
  ui.element('#comparisonStart').emit('input');
  compare.emit('click');
  await flush();
  assert.equal(ui.calls('comparison').length, 1);
  oldWindow.resolve(clip(0, 10, {mix: {}}));
  await flush();
  assert.equal(ui.element('#comparisonTracks').children.length, 0);
  const currentWindow = ui.calls('comparison')[1];
  currentWindow.resolve(clip(4, 10, {qq: {}, qq_soft: {}}));
  await flush();
  const [qq, soft] = ui.element('#comparisonTracks').children;
  assert.deepEqual([qq.textContent, soft.textContent], ['QQ', 'QQ 柔和']);
  qq.emit('click');
  await flush();
  const oldTrack = ui.calls('comparisonAudio')[0];
  soft.emit('click');
  await flush();
  assert.equal(ui.calls('comparisonAudio').length, 1);
  oldTrack.resolve(audio('stale', 0, 2));
  await flush();
  const player = ui.element('#comparisonAudio');
  assert.equal(player.src, undefined);
  const currentTrack = ui.calls('comparisonAudio')[1];
  assert.equal(currentTrack.args.track, 'qq_soft');
  assert.equal(currentTrack.args.chunk, 0);
  currentTrack.resolve(audio('soft'));
  await flush();
  const softUrl = player.src;
  const lateMetadata = player.onloadedmetadata;
  qq.emit('click');
  await flush();
  await loadRegular(ui, 'next');
  ui.calls('comparisonAudio')[2].resolve(audio('old job'));
  lateMetadata();
  await flush();
  assert.equal(player.src, undefined);
  assert.equal(player.paused, true);
  assert.equal(ui.element('#comparisonTracks').children.length, 0);
  assert.match(ui.element('#comparisonStatus').textContent, /载入/);
  assert.ok(ui.revoked.includes(softUrl));
});


test('starting a fresh source search clears the previously selected track', () => {
  const ui = setup();
  ui.api.S.selectedTrack = {title: '一首歌', songmid: 'old-version'};
  ui.element('#pickedBanner').style.display = 'flex';
  ui.element('#btnSearch').emit('click');
  assert.equal(ui.api.S.selectedTrack, null);
  assert.equal(ui.element('#pickedBanner').style.display, 'none');
  assert.equal(ui.calls('search').length, 1);
});

test('late same-name search replies cannot replace the chosen provider version', async () => {
  const ui = setup();
  const search = ui.element('#btnSearch');
  const results = ui.element('#searchResults');
  search.emit('click');
  search.emit('click');
  const [oldRequest, newRequest] = ui.calls('search');
  newRequest.resolve({tracks: [{title: '一首歌', origin: 'qq', provider_id: 'qq:new-version'}]});
  await flush();
  results.children[0].emit('click');
  oldRequest.resolve({tracks: [{title: '一首歌', origin: 'qq', provider_id: 'qq:old-version'}]});
  await flush();
  results.children[0].emit('click');
  assert.equal(ui.api.S.selectedTrack.provider_id, 'qq:new-version');
  ui.render();
  assert.equal(ui.payload().selected_track.provider_id, 'qq:new-version');
});

test('editing the search input invalidates a pending result and an old selection', async () => {
  const ui = setup();
  const search = ui.element('#btnSearch');
  const song = ui.element('#song');
  search.emit('click');
  song.value = '另一首歌';
  song.emit('input');
  ui.calls('search')[0].resolve({tracks: [{title: '一首歌', origin: 'qq', provider_id: 'qq:old-version'}]});
  await flush();
  assert.equal(ui.element('#searchResults').style.display, 'none');
  assert.equal(ui.element('#searchResults').children.length, 0);
  assert.equal(search.disabled, false);
  ui.render();
  assert.equal(ui.payload().song, '另一首歌');
  assert.equal('selected_track' in ui.payload(), false);
});

test('play preset exit restores original draft even after failed sync-to-chat, and mix edit updates badge', async () => {
  const ui = setup();
  // 准备两个预设：猫猫（soft）与肥鱼（classic）
  const catVoice = {
    pitch: 0, auto_pitch: true, pitch_mode: 'auto', octave_repair: 'conservative',
    mix_profile: 'soft', index_rate: 0.52, protect: 0.36, volume_envelope: 0.15,
    f0_method: 'rmvpe', f0_autotune: false, f0_autotune_strength: 0.5,
    formant_shifting: false, formant_qfrency: 1.0, formant_timbre: 1.0, vocal_reverb: true,
    model: '/models/a.pth', index: '/models/a.index',
  };
  ui.api.S.presetMap = {'猫猫': catVoice};
  ui.api.S.draft.index_rate = 0.41;
  ui.element('#playPresetSelect').value = '猫猫';
  ui.element('#btnPlayPresetLoad').emit('click');
  assert.equal(ui.api.S.draft.index_rate, 0.52);
  assert.match(ui.element('#playDraftBadge').textContent, /试听预设.*猫猫/);
  assert.equal(ui.element('#btnPlayPresetExit').style.display, '');

  // 修改混音风格应立即刷新徽章为「改自 猫猫」
  ui.element('#tuningMixProfile').value = 'classic';
  ui.element('#tuningMixProfile').emit('change');
  assert.match(ui.element('#playDraftBadge').textContent, /改自 猫猫/);

  // 同步到群聊失败时：S.live 不被污染，快照仍在，点退出预设仍可恢复 0.41 原草稿
  const beforeLive = JSON.stringify(ui.api.S.live);
  let saveCalls = 0;
  ui.maibot.action = (name) => {
    if (name === 'save') { saveCalls++; return Promise.resolve({ok: false, error: '保存被拒绝'}); }
    return Promise.resolve({ok: true});
  };
  ui.element('#btnApplyToRoute').emit('click');
  await flush();
  assert.equal(saveCalls, 1);
  assert.equal(JSON.stringify(ui.api.S.live), beforeLive);
  assert.ok(ui.api.S.draftBeforePreset);
  assert.equal(ui.element('#btnPlayPresetExit').style.display, '');

  ui.element('#btnPlayPresetExit').emit('click');
  assert.equal(ui.api.S.draft.index_rate, 0.41);
  assert.equal(ui.element('#btnPlayPresetExit').style.display, 'none');
  assert.equal(ui.element('#playDraftBadge').textContent, '独立草稿');
});

test('late presetSave and sync-to-chat replies never overwrite switched preset B or clear its exit snapshot', async () => {
  const ui = setup();
  const presetA = {
    pitch: 0, auto_pitch: true, pitch_mode: 'auto', octave_repair: 'conservative',
    mix_profile: 'soft', index_rate: 0.52, protect: 0.36, volume_envelope: 0.15,
    f0_method: 'rmvpe', f0_autotune: false, f0_autotune_strength: 0.5,
    formant_shifting: false, formant_qfrency: 1.0, formant_timbre: 1.0, vocal_reverb: true,
    model: '/models/a.pth', index: '/models/a.index',
  };
  const presetB = {
    ...presetA, mix_profile: 'classic', index_rate: 0.28, protect: 0.45,
  };
  ui.api.S.presetMap = {'A': presetA, 'B': presetB};
  ui.api.S.draft.index_rate = 0.33;

  const pendingActions = [];
  ui.maibot.action = (name, args) => new Promise(resolve => {
    pendingActions.push({name, args, resolve});
  });

  // 1) 载入 A -> 点存为预设（暂不回包）-> 立刻切 B -> A 晚到回包不能覆盖 B
  ui.element('#playPresetSelect').value = 'A';
  ui.element('#btnPlayPresetLoad').emit('click');
  assert.equal(ui.api.S.draft.index_rate, 0.52);

  ui.element('#btnPlayPresetSave').emit('click');
  ui.element('#presetName').value = 'A_copy';
  ui.element('#btnNameOk').emit('click');
  await flush();
  assert.equal(pendingActions.length, 1);
  assert.equal(pendingActions[0].name, 'presetSave');

  ui.element('#playPresetSelect').value = 'B';
  ui.element('#btnPlayPresetLoad').emit('click');
  assert.equal(ui.api.S.draft.index_rate, 0.28);

  pendingActions[0].resolve({ok: true, name: 'A_copy', voice: presetA});
  await flush();
  assert.equal(ui.api.S.draft.index_rate, 0.28);
  assert.equal(ui.api.S.draftPresetName, 'B');

  // 2) 切回 A -> 同步到群聊（暂不回包）-> 立刻切 B -> 同步 A 晚到回包不能清掉 B 的退出快照
  ui.element('#playPresetSelect').value = 'A';
  ui.element('#btnPlayPresetLoad').emit('click');
  ui.element('#btnApplyToRoute').emit('click');
  await flush();
  assert.equal(pendingActions.length, 2);
  assert.equal(pendingActions[1].name, 'save');

  ui.element('#playPresetSelect').value = 'B';
  ui.element('#btnPlayPresetLoad').emit('click');
  assert.equal(ui.api.S.draft.index_rate, 0.28);

  pendingActions[1].resolve({ok: true, voice: presetA});
  await flush();
  // 群聊已正确保存为 A，同时 B 的草稿和原始退出快照（0.33）均完好
  assert.equal(ui.api.S.live.index_rate, 0.52);
  assert.equal(ui.api.S.draft.index_rate, 0.28);
  assert.equal(ui.api.S.draftPresetName, 'B');
  assert.ok(ui.api.S.draftBeforePreset);
  assert.equal(ui.element('#btnPlayPresetExit').style.display, '');

  ui.element('#btnPlayPresetExit').emit('click');
  assert.equal(ui.api.S.draft.index_rate, 0.33);
  assert.equal(ui.element('#btnPlayPresetExit').style.display, 'none');
});

test('api update banner renders local one-click update, remote manual guide, and dismisses cleanly', async () => {
  const ui = setup();
  const banner = ui.element('#apiUpdateBanner');
  const runBtn = ui.element('#btnApiUpdateRun');
  const copyBtn = ui.element('#btnApiUpdateCopy');

  // 1) 本机后端落后：展示一键更新按钮并触发 apiUpdateRun
  ui.api.paintApiUpdate({
    current_version: '0.3.1',
    target_version: '0.3.2',
    target_tag: 'v0.3.2',
    needs_update: true,
    can_oneclick_update: true,
    updating: false,
  });
  assert.equal(banner.classList.contains('on'), true);
  assert.equal(runBtn.style.display, '');
  assert.equal(copyBtn.style.display, 'none');
  assert.match(runBtn.textContent, /0\.3\.2/);

  runBtn.emit('click');
  await flush();
  assert.equal(ui.actions.at(-1).name, 'apiUpdateRun');
  assert.equal(ui.actions.at(-1).target_tag, 'v0.3.2');
  assert.equal(runBtn.disabled, true);
  assert.equal(ui.element('#apiUpdateTag').textContent, '更新中');

  // 2) 远程后端落后：隐藏本机覆盖按钮，显示复制升级命令
  ui.api.paintApiUpdate({
    current_version: '0.3.1',
    target_version: '0.3.2',
    target_tag: 'v0.3.2',
    needs_update: true,
    can_oneclick_update: false,
    manual_cmd: 'bash install.sh --update',
    updating: false,
  });
  assert.equal(banner.classList.contains('on'), true);
  assert.equal(runBtn.style.display, 'none');
  assert.equal(copyBtn.style.display, '');
  assert.match(ui.element('#apiUpdateMsg').textContent, /install\.sh --update/);

  // 3) 点击「稍后」隐藏当前目标版本提示，新版本出现或开始更新时仍可重新提示
  ui.element('#btnApiUpdateDismiss').emit('click');
  assert.equal(banner.classList.contains('on'), false);
  ui.api.paintApiUpdate({
    current_version: '0.3.1',
    target_version: '0.3.2',
    needs_update: true,
    can_oneclick_update: true,
    updating: false,
  });
  assert.equal(banner.classList.contains('on'), false);
  ui.api.paintApiUpdate({
    current_version: '0.3.1',
    target_version: '0.3.3',
    needs_update: true,
    can_oneclick_update: true,
    updating: false,
  });
  assert.equal(banner.classList.contains('on'), true);
});

test('conflict modal opens on outdated-API 404 error, busy/rollback update failure, and wires apiUpdateCheck', async () => {
  const ui = setup();
  const modal = ui.element('#apiConflictModal');
  const updBtn = ui.element('#btnConflictUpdate');

  // 1) 后端版本落后且调用新功能返 404 -> 自动弹出版本冲突引导弹窗
  ui.api.paintApiUpdate({
    current_version: '0.3.1',
    target_version: '0.3.2',
    target_tag: 'v0.3.2',
    needs_update: true,
    can_oneclick_update: true,
    updating: false,
  });
  const prompted = ui.api.maybePromptApiUpgradeConflict('HTTP 404 Not Found', '常唱曲库');
  assert.equal(prompted, true);
  assert.equal(modal.classList.contains('on'), true);
  assert.match(ui.element('#apiConflictDesc').textContent, /常唱曲库/);
  assert.equal(updBtn.style.display, '');

  // 2) 更新完成后收到失败/回滚结果 -> 弹出冲突详情弹窗并给重试按钮
  ui.api.paintApiUpdate({
    current_version: '0.3.1',
    target_version: '0.3.2',
    needs_update: true,
    can_oneclick_update: true,
    updating: true,
    stage: '正在启动新版…',
  });
  ui.api.paintApiUpdate({
    current_version: '0.3.1',
    target_version: '0.3.2',
    needs_update: true,
    can_oneclick_update: true,
    updating: false,
    last_result: {
      ok: false,
      rolled_back: true,
      conflict_code: 'rolled_back',
      message: '新版启动失败，已自动恢复旧版 v0.3.1',
    },
  });
  assert.equal(modal.classList.contains('on'), true);
  assert.match(ui.element('#apiConflictTitle').textContent, /自动回滚/);
  assert.match(updBtn.textContent, /重试/);

  // 3) 页面主动调用 checkApiUpdateRemote 走 apiUpdateCheck RPC
  const checkPromise = ui.api.checkApiUpdateRemote(true);
  await flush();
  assert.equal(ui.calls('apiUpdateCheck').length, 1);
  assert.equal(ui.calls('apiUpdateCheck')[0].args.refresh, true);
  ui.calls('apiUpdateCheck')[0].resolve({
    current_version: '0.3.1',
    target_version: '0.3.4',
    needs_update: true,
    can_oneclick_update: true,
    updating: false,
  });
  await checkPromise;
  assert.equal(ui.api.S.apiUpdate.target_version, '0.3.4');
});
