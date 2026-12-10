/* Drive the built UI in Chromium using its local DevTools protocol. */
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { setTimeout as delay } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const approvedTemp = join(process.env.LOCALAPPDATA ?? tmpdir(), 'Temp', 'opencode');
const temporary = mkdtempSync(join(existsSync(approvedTemp) ? approvedTemp : tmpdir(), 'timetable-ui-'));
const assets = process.argv[2] ? resolve(process.argv[2]) : null;
const browserCommand = process.env.CHROME ?? [
  'C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe',
  'C:\\Program Files (x86)\\Microsoft\\Edge\\Application\\msedge.exe',
  '/usr/bin/chromium', '/usr/bin/google-chrome',
].find(existsSync);

function endpoint(child, stream, pattern) {
  return new Promise((resolveEndpoint, reject) => {
    const timer = setTimeout(() => reject(new Error(`No startup endpoint from ${child.spawnfile}`)), 15000);
    child.once('error', (error) => { clearTimeout(timer); reject(error); });
    child.once('exit', (code) => { clearTimeout(timer); reject(new Error(`${child.spawnfile} exited (${code})`)); });
    let output = '';
    stream.on('data', (data) => {
      output += data;
      const match = output.match(pattern);
      if (match) { clearTimeout(timer); resolveEndpoint(match[1]); }
    });
  });
}

async function connect(url) {
  const socket = new WebSocket(url);
  await new Promise((opened, failed) => {
    socket.addEventListener('open', opened, { once: true });
    socket.addEventListener('error', failed, { once: true });
  });
  let nextId = 0;
  const pending = new Map();
  socket.addEventListener('message', (event) => {
    const message = JSON.parse(event.data);
    const task = pending.get(message.id);
    if (!task) return;
    clearTimeout(task.timer);
    pending.delete(message.id);
    if (message.error) task.reject(new Error(message.error.message));
    else task.resolve(message.result);
  });
  const command = (method, params = {}) => new Promise((resolveCommand, reject) => {
    const id = ++nextId;
    const timer = setTimeout(() => { pending.delete(id); reject(new Error(`${method} timed out`)); }, 8000);
    pending.set(id, { timer, reject, resolve: resolveCommand });
    socket.send(JSON.stringify({ id, method, params }));
  });
  const evaluate = async (expression) => {
    const value = await command('Runtime.evaluate', { expression, returnByValue: true, awaitPromise: true });
    if (value.exceptionDetails) throw new Error(value.exceptionDetails.exception?.description ?? value.exceptionDetails.text);
    return value.result.value;
  };
  return { command, evaluate, socket };
}

async function waitUntil(cdp, expression, milliseconds = 12000) {
  const end = Date.now() + milliseconds;
  while (Date.now() < end) {
    if (await cdp.evaluate(expression)) return;
    await delay(75);
  }
  throw new Error(`${expression} did not become true: ${await cdp.evaluate("document.getElementById('notice')?.textContent")}`);
}

let server, browser, cdp;
const recordDemo = Boolean(assets && process.argv.includes('--demo'));
const frames = [];
async function startServer() {
  server = spawn(process.env.PYTHON ?? 'python', ['-B', 'scripts/serve.py', '--port', '0', '--root', join(temporary, 'profiles'), '--no-seed'],
    { cwd: root, stdio: ['ignore', 'pipe', 'pipe'] });
  server.stderr.resume();
  return endpoint(server, server.stdout, /(http:\/\/127\.0\.0\.1:\d+)\//);
}

try {
  if (!browserCommand) throw new Error('Set CHROME to a Chromium or Chrome executable.');
  let origin = await startServer();
  browser = spawn(browserCommand, ['--headless=new', '--disable-gpu', '--no-first-run', '--no-default-browser-check',
    '--remote-debugging-port=0', `--user-data-dir=${join(temporary, 'browser')}`, 'about:blank'],
    { stdio: ['ignore', 'ignore', 'pipe'] });
  const debug = await endpoint(browser, browser.stderr, /DevTools listening on (ws:\/\/127\.0\.0\.1:\d+)/);
  const targets = await (await fetch(debug.replace('ws:', 'http:') + '/json/list')).json();
  cdp = await connect(targets.find((target) => target.type === 'page').webSocketDebuggerUrl);
  await cdp.command('Emulation.setDeviceMetricsOverride', { width: 1366, height: 1000, deviceScaleFactor: 1, mobile: false });
  await cdp.command('Emulation.setFocusEmulationEnabled', { enabled: true });
  await cdp.command('Page.navigate', { url: origin });
  await waitUntil(cdp, "document.getElementById('profile-context')?.textContent === 'No active profile'");

  const click = (selector) => cdp.evaluate(`document.querySelector(${JSON.stringify(selector)}).click()`);
  const change = (id, value) => cdp.evaluate(`(() => {
    const node = document.getElementById(${JSON.stringify(id)});
    node.value = ${JSON.stringify(value)};
    node.dispatchEvent(new Event('change', { bubbles: true }));
  })()`);
  const screenshot = async (name, caption) => {
    if (!assets) return;
    mkdirSync(assets, { recursive: true });
    await delay(200);
    const { data } = await cdp.command('Page.captureScreenshot', { format: 'png' });
    if (name) writeFileSync(join(assets, name), Buffer.from(data, 'base64'));
    if (recordDemo && caption) frames.push({ image: `data:image/png;base64,${data}`, caption });
  };

  await click('#nav-profiles');
  const tree = await cdp.command('DOM.getDocument');
  for (const file of ['dataset', 'policies', 'curriculum']) {
    const { nodeId } = await cdp.command('DOM.querySelector', { nodeId: tree.root.nodeId, selector: `#${file}-file` });
    await cdp.command('DOM.setFileInputFiles', { nodeId, files: [join(root, 'tests', 'fixtures', 'university-b', `${file}.json`)] });
  }
  await click('#import-form button');
  await waitUntil(cdp, "document.getElementById('notice').textContent.includes('Profile imported')");
  await screenshot('profiles.png', '1. Import and activate an independent university profile');
  await click('#use-profile');
  await waitUntil(cdp, "!document.getElementById('run-screen').hidden && document.getElementById('section').value === 'GROUP-A'");
  assert.equal(await cdp.evaluate("document.getElementById('algorithm').value"), 'sa');
  assert.match(await cdp.evaluate("document.getElementById('student-policy-summary').textContent"), /Preferred finish: 16:30/);

  await change('algorithm', 'ga');
  await change('candidate-budget', '8');
  if (recordDemo) await screenshot(null, '2. Select the programme, semester, section and GA');
  // Hold the real generate response so the loading state can be tested on a fast fixture.
  const holdGeneration = (overrides = {}) => cdp.evaluate(`(() => {
    const fetchRequest = window.fetch;
    const release = new Promise(resolve => { window.releaseGeneration = resolve; });
    window.fetch = async (url, options) => {
      if (url !== '/api/generate') return fetchRequest(url, options);
      window.fetch = fetchRequest;
      const body = { ...JSON.parse(options.body), ...${JSON.stringify(overrides)} };
      const response = await fetchRequest(url, { ...options, body: JSON.stringify(body) });
      await release;
      return response;
    };
  })()`);
  await holdGeneration();
  await click('#generate');
  await waitUntil(cdp, "!document.getElementById('run-progress').hidden && document.getElementById('generate').disabled");
  const stageSize = "document.getElementById('run-progress').getBoundingClientRect().toJSON()";
  const loading = await cdp.evaluate(stageSize);
  assert.ok(loading.height > 400, 'The animation should fill the results area');
  assert.equal(await cdp.evaluate("document.getElementById('run-progress-message').textContent"), 'Genetic Algorithm · From scratch');
  const orbTransform = "getComputedStyle(document.querySelector('.run-progress-orb')).transform";
  const initialTransform = await cdp.evaluate(orbTransform);
  await waitUntil(cdp, `${orbTransform} !== ${JSON.stringify(initialTransform)}`);
  await waitUntil(cdp, "parseInt(document.getElementById('run-progress-elapsed').textContent, 10) >= 1");
  await cdp.command('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-reduced-motion', value: 'reduce' }] });
  assert.deepEqual(await cdp.evaluate("Array.from(document.querySelectorAll('.run-progress-orb, .run-progress-sphere'), node => getComputedStyle(node).animationName)"), ['none', 'none']);
  await cdp.command('Emulation.setEmulatedMedia', { features: [] });
  await cdp.evaluate('window.releaseGeneration()');
  await waitUntil(cdp, "!document.getElementById('results').hidden && document.getElementById('metrics').textContent.includes('3/3')");
  assert.equal(await cdp.evaluate("document.getElementById('run-progress').hidden && !document.getElementById('generate').disabled"), true);
  assert.equal(await cdp.evaluate("document.getElementById('results').getBoundingClientRect().width"), loading.width);
  const sectionQuality = await cdp.evaluate("document.getElementById('section-quality').textContent");
  assert.match(sectionQuality, /One-class days: .*Finishes after 16:30:/);
  await change('filter-teacher', 'LECT-A');
  assert.equal(await cdp.evaluate("document.getElementById('section-quality').textContent"), sectionQuality);
  await change('filter-teacher', '');
  await change('filter-group', '');
  assert.equal(await cdp.evaluate("document.querySelectorAll('.meeting').length"), 3);
  await change('filter-teacher', 'LECT-A');
  assert.equal(await cdp.evaluate("document.querySelectorAll('.meeting').length"), 2);
  await change('filter-teacher', '');
  await cdp.evaluate("document.getElementById('score-panel').open = true");
  assert.match(await cdp.evaluate("document.getElementById('scores').textContent"), /Student convenience subtotal.*Student attendance days.*Daily student workload/);
  await screenshot('timetable.png', '3. Check the timetable, hard conflicts and optimization scores');
  await change('revision-name', 'University B baseline');
  await click('#save-form button');
  await waitUntil(cdp, "document.getElementById('notice').textContent.includes('as revision 1')");
  const state = await (await fetch(origin + '/api/state')).json();
  const parent = state.timetables[0].id;
  const saved = await (await fetch(`${origin}/api/timetable?id=${parent}`)).json();
  assert.equal(saved.config.generation_mode, 'scratch');
  assert.equal(saved.initialization.source, 'constructed');
  const affected = saved.meetings.find((meeting) => meeting.offering_id === 'O-LEC-A');
  await click('#load-revision');
  await waitUntil(cdp, "document.getElementById('notice').textContent.startsWith('Loaded')");
  await cdp.evaluate("document.getElementById('repair-settings').open = true");
  await change('algorithm', 'sa');
  await change('baseline', parent);
  await change('exception-kind', 'room');
  await change('exception-id', affected.room_code);
  await change('exception-period', affected.start_slot_id);
  if (recordDemo) {
    await cdp.evaluate("document.getElementById('repair-settings').scrollIntoView({block: 'center'})");
    await screenshot(null, '4. Close a room period and repair the saved baseline with SA');
  }
  await click('#repair');
  await waitUntil(cdp, "document.getElementById('result-meta').textContent.includes('Annealing') && document.getElementById('notice').textContent === 'Timetable ready.'");
  assert.equal(await cdp.evaluate("document.getElementById('metrics').textContent.includes('3/3Hard violations0')"), true);
  await change('revision-name', 'University B repaired');
  await click('#save-form button');
  await waitUntil(cdp, "document.getElementById('notice').textContent.includes('as revision 2')");
  const csv = await cdp.evaluate("fetch(document.getElementById('export').href).then(response => response.text())");
  assert.match(csv, /course_code/);
  assert.match(csv, /O-LEC-A\/1/);
  const finalState = await (await fetch(origin + '/api/state')).json();
  assert.equal(finalState.timetables.find((item) => item.revision === 2).parent_id, parent);
  if (recordDemo) await screenshot(null, '5. Save the repaired revision and download a filtered CSV');

  await cdp.command('Page.reload');
  await waitUntil(cdp, "document.getElementById('revision-list')?.options.length === 3");

  // Put the higher-semester section first in the published week to check that
  // the section filter is ordered by semester, not the first class it sees.
  const { dataset, policies } = await (await fetch(`${origin}/api/profile?id=${saved.profile_id}`)).json();
  policies.student_convenience = { preferred_earliest_start: '09:00', preferred_latest_finish: '15:00',
    preferred_max_daily_contact_minutes: 180 };
  const evening = dataset.groups.find((group) => group.id === 'GROUP-B');
  evening.semester = 1;
  evening.curriculum_version_id = null;
  dataset.rooms.find(room => room.code === 'HALL-1').availability = { verification: 'UNKNOWN' };
  dataset.room_availability_matrix = { rooms: { 'HALL-1': [
    { weekday: 'Mon', start: '09:00', end: '10:30', status: 'UNAVAILABLE', verification: 'VERIFIED', source_cell: 'Facilities!B4' },
    { weekday: 'Mon', start: '10:40', end: '12:10', status: 'AVAILABLE', verification: 'VERIFIED', source_cell: 'Facilities!B5' },
  ] } };
  dataset.baseline = [
    { offering_id: 'O-LEC-A', session_index: 1, weekday: 'Thu', start: '09:00', room_code: 'HALL-1', verification: 'VERIFIED' },
    { offering_id: 'O-LAB-A', session_index: 1, weekday: 'Mon', start: '09:00', room_code: 'LAB-X', verification: 'VERIFIED' },
    { offering_id: 'O-LEC-B', session_index: 1, weekday: 'Wed', start: '13:00', room_code: 'HALL-1', verification: 'VERIFIED' },
  ];
  const edited = await fetch(`${origin}/api/profiles`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ action: 'edit', profile_id: saved.profile_id, dataset, policies, note: 'Test published starting method' }),
  });
  assert.equal(edited.ok, true, await edited.text());
  await cdp.command('Page.reload');
  await waitUntil(cdp, "document.getElementById('profile-revision')?.textContent.includes('revision 2') && !document.getElementById('starting-reference').disabled");
  assert.equal(await cdp.evaluate("document.getElementById('starting-scratch').checked && !document.getElementById('advanced-settings').open"), true);
  assert.match(await cdp.evaluate("document.getElementById('starting-method-summary').textContent"), /Generate From Scratch/);
  assert.match(await cdp.evaluate("document.getElementById('student-policy-summary').textContent"), /Preferred student hours: start from 09:00, finish by 15:00/);
  await click('#nav-profiles');
  await click('#room-availability-button');
  await waitUntil(cdp, "!document.getElementById('room-availability-panel').hidden");
  assert.match(await cdp.evaluate("document.getElementById('room-availability-counts').textContent"), /Confirmed available: 1 · Confirmed unavailable: 1 · Unknown: 10/);
  assert.match(await cdp.evaluate("document.getElementById('room-availability-evidence').textContent"), /verifiedFacilities!B4/);
  await click('#nav-run');
  await change('algorithm', 'ga');
  await change('candidate-budget', '0');
  await click('#generate');
  await waitUntil(cdp, "document.getElementById('result-meta').textContent.includes('Generate From Scratch') && document.getElementById('initialization-summary').textContent.includes('without published placements')");
  assert.match(await cdp.evaluate("document.getElementById('comparison-summary').textContent"), /imported timetable \(reporting only\)/);
  await click('#advanced-settings > summary');
  await click('#starting-reference');
  assert.match(await cdp.evaluate("document.getElementById('starting-method-summary').textContent"), /Use Existing Timetable as Reference/);
  await click('#advanced-settings > summary');
  await click('#generate');
  await waitUntil(cdp, "document.getElementById('result-meta').textContent.includes('Use Existing Timetable as Reference') && document.getElementById('initialization-summary').textContent.includes('repairing the reference')");
  assert.match(await cdp.evaluate("document.getElementById('room-capacity').textContent"), /Required lab meetings1/);
  assert.match(await cdp.evaluate("document.getElementById('comparison-summary').textContent"), /0\/3 sessions changed/);
  assert.deepEqual(await cdp.evaluate("Array.from(document.getElementById('filter-group').options, option => option.value)"),
    ['', 'GROUP-B', 'GROUP-A']);
  assert.equal(await cdp.evaluate("document.getElementById('filter-group').value"), 'GROUP-A');

  // A second request replaces the old results while it runs and restores them if it fails.
  await holdGeneration({ expected_profile_id: 'stale-profile' });
  await click('#generate');
  await waitUntil(cdp, "!document.getElementById('run-progress').hidden");
  const resultsDisplayed = "getComputedStyle(document.getElementById('results')).display !== 'none'";
  assert.equal(await cdp.evaluate(resultsDisplayed), false);
  await cdp.evaluate('window.releaseGeneration()');
  await waitUntil(cdp, "document.getElementById('notice').textContent.includes('active profile changed')");
  assert.equal(await cdp.evaluate("document.getElementById('run-progress').hidden && !document.getElementById('generate').disabled"), true);
  assert.equal(await cdp.evaluate(resultsDisplayed), true);
  const runBeforeComparison = await cdp.evaluate("document.getElementById('result-meta').textContent");
  console.log('Built UI: Scratch default, Reference in Advanced, generation animation and cleanup; import, GA/SA, filters, revisions, repair and CSV passed.');

  await click('#nav-comparison');
  await waitUntil(cdp, "!document.getElementById('comparison-screen').hidden && !document.getElementById('comparison-run').disabled");
  assert.equal(await cdp.evaluate("document.getElementById('comparison-institution').value"), 'university-b');
  assert.equal(await cdp.evaluate("document.getElementById('comparison-term').value"), saved.profile_id);
  assert.equal(await cdp.evaluate("document.getElementById('comparison-seeds').valueAsNumber"), 10);
  await change('comparison-budget', '9');
  await change('comparison-population', '4');
  const experiments = {};
  for (const [method, label] of [['reference', 'Reference'], ['scratch', 'Scratch']]) {
    await change('comparison-method', method);
    await click('#comparison-run');
    await waitUntil(cdp, `!document.getElementById('comparison-results').hidden && document.getElementById('comparison-result-title').textContent === '${label} GA vs SA'`);
    assert.equal(await cdp.evaluate("document.querySelectorAll('#comparison-pairs tbody tr').length"), 20);
    assert.equal(await cdp.evaluate("document.querySelectorAll('#comparison-charts figure').length"), 6);
    const history = await (await fetch(origin + '/api/experiments')).json();
    const entry = history.find(row => row.starting_method === method);
    assert.deepEqual([entry.status, entry.completed_pairs, entry.feasible_runs], ['complete', 10, 20]);
    const result = await (await fetch(`${origin}/api/experiment?id=${entry.id}`)).json();
    experiments[method] = result;
    const convergence = result.charts.find(chart => chart.title === 'Convergence');
    assert.deepEqual(convergence.categories, [1, 2, 3, 4, 5, 6, 7, 8, 9]);
    const chartPoint = await cdp.evaluate(`(() => {
      const graph = document.querySelector('svg[aria-label="Convergence"]');
      const point = graph.querySelector('circle');
      point.focus();
      point.scrollIntoView({ block: 'center' });
      const rect = point.getBoundingClientRect();
      return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};
    })()`);
    const tooltip = "document.querySelector('svg[aria-label=\"Convergence\"]').closest('figure').querySelector('.comparison-tooltip').textContent";
    await waitUntil(cdp, `${tooltip} !== 'Hover or focus a value.'`);
    const value = await cdp.evaluate(tooltip);
    const gaValue = convergence.series[0].values[0];
    assert.ok(value.includes(`GA · 1: ${gaValue}`) || value.includes(`GA: ${gaValue}`), value);
    await cdp.command('Input.dispatchMouseEvent', { type: 'mouseMoved', ...chartPoint });
    const hover = await cdp.evaluate(tooltip);
    assert.ok(hover.includes(String(convergence.series[1].values[0])), hover);
  }
  const noComparisonSave = await (await fetch(origin + '/api/state')).json();
  assert.deepEqual(noComparisonSave.timetables, finalState.timetables);
  await click('#nav-run');
  assert.equal(await cdp.evaluate("document.getElementById('result-meta').textContent"), runBeforeComparison);
  await click('#nav-comparison');
  await click('#comparison-best button');
  await waitUntil(cdp, "!document.getElementById('comparison-inspect').hidden && document.querySelectorAll('#comparison-timetable tbody tr').length === 3");
  await change('comparison-revision-label', 'Verified comparison timetable');
  await click('#comparison-save button');
  await waitUntil(cdp, "document.getElementById('notice').textContent.includes('Saved a new timetable revision')");
  const comparedState = await (await fetch(origin + '/api/state')).json();
  assert.equal(comparedState.timetables.length, 3);
  assert.ok(finalState.timetables.every(row => comparedState.timetables.some(item => item.id === row.id)));
  const comparisonRevision = comparedState.timetables.find(row => row.label === 'Verified comparison timetable');
  const comparisonSaved = await (await fetch(`${origin}/api/timetable?id=${comparisonRevision.id}`)).json();
  assert.equal(comparisonSaved.experiment_id, experiments.scratch.id);
  assert.equal(comparisonSaved.experiment_seed, experiments.scratch.best_seeds.ga);

  const serverExited = new Promise((done) => server.once('exit', done));
  server.kill();
  await serverExited;
  origin = await startServer();
  await cdp.command('Page.navigate', { url: origin });
  await waitUntil(cdp, `document.getElementById('comparison-term')?.value === '${saved.profile_id}'`);
  await click('#nav-comparison');
  await waitUntil(cdp, "document.querySelectorAll('#comparison-history optgroup option').length === 2");
  await change('comparison-history', experiments.reference.id);
  await click('#comparison-open');
  await waitUntil(cdp, "!document.getElementById('comparison-results').hidden && document.getElementById('comparison-result-title').textContent === 'Reference GA vs SA'");

  const downloads = join(temporary, 'downloads');
  mkdirSync(downloads);
  await cdp.command('Browser.setDownloadBehavior', { behavior: 'allow', downloadPath: downloads });
  const file = `smart-time-table-generator-reference-${experiments.reference.id}`;
  for (const extension of ['csv', 'docx']) {
    await click(`#comparison-${extension}`);
    const path = join(downloads, `${file}.${extension}`);
    const end = Date.now() + 20000;
    while (!existsSync(path) && Date.now() < end) await delay(75);
    assert.ok(existsSync(path), `Browser did not download ${extension}: ${await cdp.evaluate("document.getElementById('notice').textContent")}`);
    const data = readFileSync(path);
    if (extension === 'csv') {
      const rows = data.toString('utf8').trimEnd().split(/\r?\n/);
      assert.equal(rows.length, 21);
      assert.match(rows[0], /initial_fingerprint,configuration,initial_score,final_score/);
      assert.ok(rows[1].includes(String(experiments.reference.pairs[0].runs[0].final_score.soft)));
    } else {
      assert.equal(data.subarray(0, 4).toString('hex'), '504b0304');
      assert.ok(data.length > 10000);
    }
  }
  console.log('Built Lab UI: Reference and Scratch (10 paired seeds each), six charts, explicit timetable save, history after server restart, and CSV/DOCX downloads passed.');

  if (recordDemo) {
    await cdp.command('Page.navigate', { url: 'data:text/html,<title>Timetable demo encoder</title>' });
    await waitUntil(cdp, "document.title === 'Timetable demo encoder'");
    await cdp.evaluate(`void (async () => {
      const frames = ${JSON.stringify(frames)};
      const canvas = document.createElement('canvas');
      canvas.width = 1366;
      canvas.height = 1072;
      document.body.append(canvas);
      const context = canvas.getContext('2d');
      const stream = canvas.captureStream(12);
      const recorder = new MediaRecorder(stream, { mimeType: 'video/webm', videoBitsPerSecond: 1500000 });
      const chunks = [];
      recorder.ondataavailable = event => chunks.push(event.data);
      recorder.onstop = () => {
        const reader = new FileReader();
        reader.onload = () => { window.finishedDemo = reader.result.split(',')[1]; };
        reader.readAsDataURL(new Blob(chunks, { type: 'video/webm' }));
      };
      recorder.start();
      for (const frame of frames) {
        const image = new Image();
        image.src = frame.image;
        await image.decode();
        const draw = () => {
          context.drawImage(image, 0, 0, 1366, 1000);
          context.fillStyle = '#113c39';
          context.fillRect(0, 1000, 1366, 72);
          context.fillStyle = '#fff';
          context.font = 'bold 27px system-ui';
          context.fillText(frame.caption, 50, 1046);
        };
        draw();
        const animation = setInterval(draw, 84);
        await new Promise(done => setTimeout(done, 3000));
        clearInterval(animation);
      }
      recorder.stop();
      stream.getTracks().forEach(track => track.stop());
    })().catch(error => { window.demoError = error.message; });`);
    await waitUntil(cdp, 'Boolean(window.finishedDemo || window.demoError)', 30000);
    const error = await cdp.evaluate('window.demoError');
    if (error) throw new Error(error);
    const video = Buffer.from(await cdp.evaluate('window.finishedDemo'), 'base64');
    assert.equal(video.subarray(0, 4).toString('hex'), '1a45dfa3');
    assert.ok(video.length > 10000);
    writeFileSync(join(assets, 'demo.webm'), video);
    console.log(`Recorded a ${frames.length * 3}-second browser walkthrough.`);
  }
} finally {
  cdp?.socket.close();
  browser?.kill();
  server?.kill();
  for (const child of [browser, server]) {
    if (child?.pid && child.exitCode === null) {
      await Promise.race([new Promise((done) => child.once('exit', done)), delay(1500)]);
    }
  }
  try { rmSync(temporary, { recursive: true, force: true, maxRetries: 4 }); }
  catch (error) { console.warn(`Temporary browser workspace cleanup: ${error.code}`); }
}
