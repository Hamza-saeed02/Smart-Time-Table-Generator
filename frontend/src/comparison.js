const $ = (id) => document.getElementById(id);
const algorithms = ['ga', 'sa'];
const colors = ['#23695c', '#765289'];
function format(value) {
  if (value == null) return 'N/A';
  if (typeof value !== 'number') return String(value);
  return value !== 0 && Math.abs(value) < .0001 ? value.toPrecision(3) : value.toFixed(4);
}
const methodLabel = (method) => method === 'scratch' ? 'Scratch' : 'Reference';
const experimentPath = (id, suffix = '') => `/api/experiment${suffix}?${new URLSearchParams({ id })}`;

function drawChart(spec, element) {
  const card = element('figure', undefined, 'comparison-chart');
  card.append(element('figcaption', spec.title));
  const tooltip = element('p', 'Hover or focus a value.', 'comparison-tooltip');
  tooltip.setAttribute('role', 'status');
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 640 320');
  svg.setAttribute('role', 'group');
  svg.setAttribute('aria-label', spec.title);
  card.append(svg, tooltip);
  const add = (tag, attrs, text) => {
    const node = document.createElementNS(svg.namespaceURI, tag);
    for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    svg.append(node);
    return node;
  };
  const values = spec.series.flatMap((series) => series.values.filter((value) => value != null));
  if (!values.length) {
    add('text', { x: 320, y: 150, 'text-anchor': 'middle' }, 'No comparable feasible observations');
    tooltip.textContent = '';
    return card;
  }
  const left = 70, top = 17, width = 550, height = 177;
  const bars = spec.kind === 'bar';
  const maximum = Math.max(...spec.series.flatMap((series) => series.values.map((value, i) => (value ?? 0) + (series.errors?.[i] ?? 0))));
  const minimum = bars
    ? Math.min(0, ...spec.series.flatMap((series) => series.values.map((value, i) => (value ?? 0) - (series.errors?.[i] ?? 0))))
    : Math.min(...values);
  const high = maximum + (maximum - minimum || 1) * .08;
  const count = spec.categories.length;
  const first = spec.categories[0];
  const last = spec.categories.at(-1);
  const x = bars ? (i) => left + width * (i + .5) / count
    : (i) => left + width * (count === 1 ? .5 : (spec.categories[i] - first) / (last - first));
  const y = (value) => top + height * (high - value) / (high - minimum);
  const text = (px, py, value, attrs = {}) => add('text', { x: px, y: py, fill: '#274247', 'font-size': 11, ...attrs }, value);
  for (let i = 0; i <= 4; i += 1) {
    const value = minimum + (high - minimum) * i / 4;
    add('line', { x1: left, y1: y(value), x2: left + width, y2: y(value), stroke: '#dae6e2' });
    text(left - 6, y(value) + 4, Number(value.toPrecision(3)), { 'text-anchor': 'end' });
  }
  add('path', { d: `M${left} ${top}V${top + height}H${left + width}`, fill: 'none', stroke: '#819995' });
  const stride = bars ? 1 : Math.max(1, Math.ceil(count / 8));
  spec.categories.forEach((label, i) => {
    if (i % stride && i !== count - 1) return;
    const rotate = bars && count > 3;
    const labelY = top + height + 15;
    text(x(i), labelY, label, { 'text-anchor': rotate ? 'end' : 'middle',
      ...(rotate ? { transform: `rotate(-29 ${x(i)} ${labelY})`, 'font-size': 10 } : {}) });
  });
  text(left + width / 2, 281, spec.x_label, { 'text-anchor': 'middle' });
  text(15, top + height / 2, spec.y_label, { transform: `rotate(-90 15 ${top + height / 2})`, 'text-anchor': 'middle' });
  const barWidth = width / Math.max(count, 4) * .32;
  spec.series.forEach((series, group) => {
    const color = colors[series.label === 'GA' ? 0 : 1];
    const line = [];
    series.values.forEach((value, i) => {
      if (value == null) {
        line.push(null);
        return;
      }
      const pointX = x(i) + (bars && spec.series.length > 1 ? (group ? .53 : -.53) * barWidth : 0);
      const pointY = y(value);
      line.push([pointX, pointY]);
      if (!bars && i > 0 && line.at(-2)) {
        const [previousX, previousY] = line.at(-2);
        add('line', { x1: previousX, y1: previousY, x2: pointX, y2: pointY, stroke: color, 'stroke-width': 1.7,
          'pointer-events': 'none' });
      }
      const point = bars
        ? add('rect', { x: pointX - barWidth / 2, y: pointY, width: barWidth, height: Math.max(2, y(0) - pointY), fill: color })
        : add('circle', { cx: pointX, cy: pointY, r: count <= 24 ? 3.5 : 2.3, fill: color });
      if (count <= 24 || i % stride === 0) point.setAttribute('tabindex', '0');
      const error = series.errors?.[i];
      if (error) {
        const upper = y(value + error), lower = y(value - error);
        add('path', { d: `M${pointX} ${upper}V${lower}M${pointX - 5} ${upper}h10M${pointX - 5} ${lower}h10`,
          stroke: '#172c32', fill: 'none', 'pointer-events': 'none' });
      }
      const message = `${series.label} · ${spec.categories[i]}: ${value}${error != null ? ` (SD ${error})` : ''}${series.samples?.[i] ? ` · ${series.samples[i]} runs` : ''}`;
      const other = spec.series[1 - group];
      const paired = !bars && other?.values[i] != null ? ` | ${other.label}: ${other.values[i]}${other.samples?.[i] ? ` · ${other.samples[i]} runs` : ''}` : '';
      const title = document.createElementNS(svg.namespaceURI, 'title');
      title.textContent = message + paired;
      point.append(title);
      point.setAttribute('aria-label', title.textContent);
      point.addEventListener('focus', () => { tooltip.textContent = title.textContent; });
      point.addEventListener('pointerenter', () => { tooltip.textContent = title.textContent; });
    });
    add('rect', { x: 267 + group * 66, y: 302, width: 12, height: 8, fill: color });
    text(284 + group * 66, 310, series.label);
  });
  return card;
}

export function setupComparisonLab({ request, element, options, table, announce, refreshState }) {
  let profiles = [];
  let chosen = null;
  let inspected = null;
  let refreshTimer = null;
  let activeId = null;
  let submitting = false;
  let viewRequest = 0;
  let inspectRequest = 0;
  let savedExperiments = [];

  function updateRunButton() {
    $('comparison-run').disabled = submitting || Boolean(activeId) || !$('comparison-term').value;
  }

  function configureTerm() {
    const profile = profiles.find((row) => row.profile_id === $('comparison-term').value);
    options('comparison-programme', [['', 'Full term'], ...(profile?.programmes ?? []).map((id) => [id, `${id} only`])]);
    updateRunButton();
  }

  function configureInstitution(preferred) {
    const rows = profiles.filter((row) => row.institution_id === $('comparison-institution').value);
    options('comparison-term', rows.map((row) => [row.profile_id, `${row.term_label} · revision ${row.revision}`]), preferred);
    configureTerm();
  }

  async function history() {
    const entries = await request('/api/experiments');
    savedExperiments = entries;
    const select = $('comparison-history');
    const selected = select.value || chosen;
    select.replaceChildren(new Option('Choose a saved experiment', ''));
    const groups = [
      ['Assignment 3 — Scalability', row => row.study?.family === 'Scalability'],
      ['Assignment 3 — Sensitivity', row => row.study?.family === 'Sensitivity'],
      ['Reference GA vs SA', row => !row.study && row.starting_method === 'reference'],
      ['Scratch GA vs SA', row => !row.study && row.starting_method === 'scratch'],
    ];
    for (const [title, matches] of groups) {
      const group = element('optgroup');
      group.label = title;
      for (const row of entries.filter(matches)) {
        const status = row.status === 'complete' && row.feasible_runs === 0 ? 'no feasible runs' : row.status;
        const label = row.study ? `${row.study.label} · ${row.study.source_label} · ${row.study.batch_id.slice(0, 8)} · ${status}`
          : `${row.institution.name} · ${row.term.label} · ${row.programme ?? 'Full term'} · ${row.created_at} · ${status}`;
        group.append(new Option(label, row.id));
      }
      if (group.children.length) select.append(group);
    }
    if (entries.some((row) => row.id === selected && row.status !== 'damaged')) select.value = selected;
    $('comparison-open').disabled = !select.value;
    const damaged = entries.filter((row) => row.status === 'damaged').length;
    $('comparison-history-note').textContent = damaged ? `${damaged} saved experiment(s) could not be read.`
      : entries.length ? 'Open a saved comparison or Assignment 3 study.' : 'Completed experiments appear here automatically.';
    const active = entries.find((entry) => entry.status === 'running');
    if (active && active.id !== activeId) watch(active);
  }

  function watch(summary) {
    clearTimeout(refreshTimer);
    const { id, starting_method, completed_pairs, total_pairs } = summary;
    activeId = id;
    updateRunButton();
    $('comparison-progress').textContent = `${methodLabel(starting_method)}: ${completed_pairs}/${total_pairs} pairs complete. Running…`;
    refreshTimer = setTimeout(async () => {
      try {
        const progress = await request(experimentPath(id, '/progress'));
        if (id !== activeId) return;
        if (progress.status === 'running') { watch(progress); return; }
        activeId = null;
        updateRunButton();
        $('comparison-progress').textContent = `${methodLabel(starting_method)}: ${progress.completed_pairs}/${total_pairs} pairs · ${progress.status}.`;
        if (chosen === id) await show(id);
        else await history();
      } catch (error) {
        activeId = null;
        updateRunButton();
        announce(error.message, true);
      }
    }, 700);
  }

  function showStatistics(result) {
    const stats = result.analysis.algorithms;
    const solvers = result.study?.algorithms ?? algorithms;
    const pairedStudy = solvers.length === 2;
    const solverLabels = solvers.map(name => name.toUpperCase());
    const ranking = (label) => pairedStudy ? [label] : [];
    const rows = result.metrics.map((row) => {
      const values = solvers.map((algorithm) => row.unit === '%' && row[algorithm] != null
        ? `${(100 * row[algorithm]).toFixed(1)}%` : format(row[algorithm]));
      return [`${row.label}${row.unit === '%' ? '' : ` (${row.unit})`}`, ...values, ...ranking(row.advantage)];
    });
    rows.push(['Feasible / attempted', ...solvers.map(a => `${stats[a].feasible}/${stats[a].attempted}`), ...ranking('')]);
    $('comparison-overall').replaceChildren(table(['Metric', ...solverLabels, ...ranking('Favors')], rows));
    const paired = result.analysis.paired;
    const better = result.analysis.advantages;
    let finding = 'No pair has two feasible final timetables. There is no paired soft-penalty ranking.';
    if (!pairedStudy) finding = `This case varies one ${solverLabels[0]} parameter. Compare this solver with the 100% workload control from the same batch.`;
    else if (paired.comparable) finding = `Lower mean penalty: ${better.soft}. Lower mean runtime: ${better.runtime}. Across ${paired.comparable} feasible pairs: ${paired.ga_wins} GA wins, ${paired.sa_wins} SA wins, ${paired.ties} ties. Mean paired GA − SA: ${format(paired.mean_difference)} points; exact sign test (two-sided, excluding ties): p = ${format(paired.sign_test_p)}.`;
    $('comparison-findings').textContent = finding;
    $('comparison-components').replaceChildren(table(['Objective', 'Weight', ...solverLabels.map(s => `${s} mean points`), ...ranking('Lower mean')],
      Object.entries(result.objectives).map(([key, item]) => [item.label, result.weights[key], ...solvers.map(a => format(stats[a].components[key].weighted)), ...ranking(better.components[key])])));
    $('comparison-students').replaceChildren(table(['Student measure', 'Unit', ...solverLabels.map(s => `${s} mean`), ...ranking('Lower mean')],
      Object.entries(result.student_metric_definitions).map(([key, item]) => [item.label, item.unit, ...solvers.map(a => format(stats[a].student[key])), ...ranking(better.student[key])])));
    $('comparison-charts').replaceChildren(...result.charts.map(spec => drawChart(spec, element)));
  }

  function showConfiguration(result) {
    const { config, dataset, constraints } = result;
    $('comparison-methodology').textContent = 'Final soft penalty uses the recorded weights and shared validator. Lower penalty and runtime are better; higher improvement and feasibility are better. '
      + 'The shared start and GA population count toward the budget. Failed proposals without a complete candidate do not count. Runtime measures each algorithm separately from shared preparation.';
    const rows = [
      ['Dataset revision', dataset.revision ?? result.profile_revision], ['Dataset SHA-256', dataset.sha256], ['Policies SHA-256', dataset.policies_sha256],
      ['Scope', config.programme ? `${config.programme} only` : 'Full term'],
      ['Scheduled requirements', `${dataset.meetings} meetings · ${dataset.sections} sections · ${dataset.unresolved_offerings} unresolved offerings`],
      ['Room availability matrix', constraints.room_matrix ? dataset.room_matrix_source?.file ?? 'Enforced where known' : 'Not supplied'],
      ['Shared placement preparation', `${format(result.preparation_seconds)} s`],
      ['Search budget per solver and seed', `${config.evaluation_budget} candidate evaluations`],
      ['GA parameters', `Population ${config.ga_population} · mutation ${config.ga_mutation_rate}`],
      ['SA parameters', `Temperature ${config.sa_temperature} · cooling factor ${config.sa_cooling_rate}`],
      ['Random seeds', result.seeds.join(', ')],
    ];
    if (result.study) {
      rows.unshift(['Study batch', result.study.batch_id], ['Dataset source', result.study.source_label]);
      rows.push(['Dataset size', `${dataset.scheduled_courses} scheduled courses · ${dataset.scheduled_offerings} timed offerings · ${dataset.synthetic_meetings} synthetic meetings`],
        ['Scheduling resources', `${dataset.teachers} active teacher labels · ${dataset.rooms} rooms · ${dataset.resources} exclusive resources`]);
      if (dataset.source_sha256) rows.push(['Original revision 3 SHA-256', dataset.source_sha256]);
    }
    if (constraints.fixed_external_bookings != null) rows.push(['Fixed external bookings', constraints.fixed_external_bookings]);
    if (result.lab_capacity?.required) {
      const lab = result.lab_capacity;
      rows.push(['Lab room capacity upper bound', `${lab.required} required · ${lab.possible_upper_bound} possible · ${lab.confirmed_usable} confirmed · ${lab.unknown_capacity} additional dependent on unknown periods`]);
    }
    if (dataset.teacher_preferences_known != null) rows.push(['Teacher preference coverage', `${dataset.teacher_preferences_known}/${dataset.teachers} labels`]);
    $('comparison-config').replaceChildren(table(['Setting', 'Value'], rows));
    const warnings = result.warnings.map(row => `${row.message} (${row.runs} runs)`);
    $('comparison-warnings').replaceChildren(...[...result.assumptions, ...warnings].map(text => element('li', text)));
  }

  function inspectButton(id, seed, algorithm, label) {
    const button = element('button', label, 'secondary');
    button.type = 'button';
    button.addEventListener('click', () => inspect(id, seed, algorithm).catch(error => announce(error.message, true)));
    return button;
  }

  function showPairs(result) {
    $('comparison-best').replaceChildren(...algorithms.filter(a => result.best_seeds[a] != null)
      .map(a => inspectButton(result.id, result.best_seeds[a], a, `Inspect best ${a.toUpperCase()}`)));
    if (result.study?.family === 'Sensitivity') {
      const baseline = savedExperiments.find(row => row.study?.batch_id === result.study.batch_id && row.study.case === result.study.baseline_case);
      if (baseline) {
        const button = element('button', 'Open 100% control', 'secondary');
        button.type = 'button';
        button.onclick = () => show(baseline.id).catch(error => announce(error.message, true));
        $('comparison-best').append(button);
      }
    }
    const grid = table(['Seed', 'Algorithm', 'Initial', 'Final', 'Hard', 'Evaluations', 'Seconds', 'Status'], []);
    const body = grid.tBodies[0];
    for (const pair of result.pairs) {
      for (const run of pair.runs) {
        const row = element('tr');
        row.append(...[pair.seed, run.algorithm.toUpperCase(), format(pair.initial_score?.soft), format(run.final_score?.soft),
          run.validation.hard_violation_count, run.evaluations, format(run.runtime_seconds)].map(value => element('td', value)));
        const status = element('td', run.feasible ? 'Feasible · ' : 'Infeasible · ');
        status.append(document.createTextNode(run.stop_reason.replaceAll('_', ' ')));
        if (run.feasible) status.append(' ', inspectButton(result.id, pair.seed, run.algorithm, 'Inspect'));
        row.append(status);
        body.append(row);
      }
    }
    $('comparison-pairs').replaceChildren(grid);
  }

  async function inspect(id, seed, algorithm) {
    const sequence = ++inspectRequest;
    inspected = null;
    $('comparison-inspect').hidden = true;
    const result = await request(`/api/experiment-timetable?${new URLSearchParams({ id, seed, algorithm })}`);
    if (id !== chosen || sequence !== inspectRequest) return;
    inspected = { id, seed, algorithm };
    $('comparison-inspect').hidden = false;
    $('comparison-timetable-title').textContent = `${algorithm.toUpperCase()} timetable · seed ${seed}`;
    $('comparison-timetable-meta').textContent = `${result.rows.length}/${result.required_meetings} meetings · ${format(result.score.soft)} soft penalty · ${result.validation.status.replaceAll('_', ' ').toLowerCase()}`;
    $('comparison-timetable').replaceChildren(table(['Day', 'Time', 'Course', 'Room', 'Sections', 'Teachers'],
      result.rows.map(row => [row.weekday, `${row.start}–${row.end}`, `${row.course_code} — ${row.title}`, row.room,
        row.groups.join(', '), row.teachers.join(', ')])));
    $('comparison-save').hidden = result.derived_workload;
    $('comparison-revision-label').value = `${algorithm.toUpperCase()} comparison seed ${seed}`;
    $('comparison-inspect').scrollIntoView({ block: 'nearest' });
  }

  async function show(id) {
    const sequence = ++viewRequest;
    inspectRequest++;
    chosen = id;
    $('comparison-results').hidden = true;
    $('comparison-inspect').hidden = true;
    inspected = null;
    const progress = await request(experimentPath(id, '/progress'));
    if (sequence !== viewRequest) return;
    if (progress.status === 'running') { watch(progress); return; }
    const result = await request(experimentPath(id));
    if (sequence !== viewRequest) return;
    $('comparison-result-title').textContent = result.study ? `${result.study.family}: ${result.study.label}`
      : `${methodLabel(result.config.starting_method)} GA vs SA`;
    const diagnostics = [...new Set(result.pairs.flatMap(pair => pair.failures.map(failure => failure.message)))];
    if (result.dataset.room_matrix_source?.legend_confirmed && !result.constraints.model) {
      diagnostics.unshift('Historical result from before the staff worksheet was reclassified as occupancy evidence.');
    }
    const status = result.status === 'complete' && progress.feasible_runs === 0 ? 'completed; no feasible runs' : result.status;
    const scope = result.study?.source_label ?? result.config.programme ?? 'Full term';
    const unit = result.study?.algorithms.length === 1 ? 'seeds' : 'pairs';
    $('comparison-meta').textContent = `${result.institution.name} · ${result.term.label} · ${scope} · profile revision ${result.profile_revision} · ${result.fitness_model} · ${result.pairs.length}/${result.seeds.length} ${unit} · ${status}. ${result.error ?? ''} ${diagnostics.join(' ')}`;
    for (const [extension, path] of [['csv', '/csv'], ['docx', '/report']]) {
      const link = $(`comparison-${extension}`);
      link.href = experimentPath(id, path);
      link.download = `smart-time-table-generator-${result.config.starting_method}-${id}.${extension}`;
    }
    showStatistics(result);
    showConfiguration(result);
    showPairs(result);
    $('comparison-results').hidden = false;
    await history();
  }

  async function download(event) {
    event.preventDefault();
    const link = event.currentTarget;
    if (link.getAttribute('aria-busy') === 'true') return;
    const filename = link.download;
    link.setAttribute('aria-busy', 'true');
    try {
      const response = await fetch(link.href);
      if (!response.ok) throw new Error((await response.json()).error || 'The download failed.');
      const url = URL.createObjectURL(await response.blob());
      const file = element('a');
      file.href = url;
      file.download = filename;
      file.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (error) { announce(error.message, true); }
    finally { link.removeAttribute('aria-busy'); }
  }

  $('comparison-csv').onclick = download;
  $('comparison-docx').onclick = download;
  $('comparison-institution').onchange = () => configureInstitution();
  $('comparison-term').onchange = configureTerm;
  $('comparison-history').onchange = () => { $('comparison-open').disabled = !$('comparison-history').value; };
  $('comparison-method').onchange = () => {
    $('comparison-method-note').textContent = $('comparison-method').value === 'reference'
      ? 'Reference requires a published timetable. Both algorithms start from the same repaired placements.'
      : 'Scratch constructs a common feasible seed without using imported placements. GA then builds additional candidates within its evaluation budget.';
  };
  $('comparison-open').onclick = () => show($('comparison-history').value).catch(error => announce(error.message, true));
  $('comparison-form').onsubmit = async (event) => {
    event.preventDefault();
    if (submitting || activeId) return;
    submitting = true;
    updateRunButton();
    announce('');
    try {
      const payload = { profile_id: $('comparison-term').value, starting_method: $('comparison-method').value,
        programme: $('comparison-programme').value || null,
        expected_profile_revision: profiles.find(row => row.profile_id === $('comparison-term').value)?.revision };
      for (const [key, name] of Object.entries({ seed_count: 'seeds', evaluation_budget: 'budget', first_seed: 'first-seed',
        ga_population: 'population', ga_mutation_rate: 'mutation', sa_temperature: 'temperature', sa_cooling_rate: 'cooling' })) {
        payload[key] = $(`comparison-${name}`).valueAsNumber;
      }
      const started = await request('/api/experiments', payload);
      watch(started);
      await show(started.id);
      await history();
    } catch (error) {
      announce(error.message, true);
    } finally { submitting = false; updateRunButton(); }
  };
  $('comparison-save').onsubmit = async (event) => {
    event.preventDefault();
    if (!inspected) return;
    const submit = event.submitter;
    if (submit) submit.disabled = true;
    try {
      const saved = await request('/api/experiment-timetable', { ...inspected, label: $('comparison-revision-label').value });
      await refreshState();
      announce(`Saved a new timetable revision: ${saved.label}.`);
    } catch (error) { announce(error.message, true); }
    finally { if (submit) submit.disabled = false; }
  };

  return {
    open: () => history().catch(error => announce(error.message, true)),
    setProfiles(rows, activeId) {
      const previous = $('comparison-term').value;
      const programme = $('comparison-programme').value;
      profiles = rows;
      const profile = rows.find(row => row.profile_id === previous) ?? rows.find(row => row.profile_id === activeId);
      options('comparison-institution', [...new Map(rows.map(row => [row.institution_id, row.institution_name]))], profile?.institution_id);
      configureInstitution(profile?.profile_id);
      if ([...$('comparison-programme').options].some(option => option.value === programme)) $('comparison-programme').value = programme;
    },
  };
}
