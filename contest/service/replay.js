// The match player from the supplied portal, adapted to Contest's v1 archives.
window.ContestReplay = (() => {
  'use strict';
  const view = document.getElementById('match-replay');
  const field = name => document.getElementById('replay-' + name);
  const canvas = field('canvas');
  const slider = field('seek');
  const sideNames = ['蓝方', '红方'];
  const sideCards = [...view.querySelectorAll('.replay-side')];
  const speeds = [...view.querySelectorAll('[data-speed]')];
  const direction = {U: '上', D: '下', L: '左', R: '右'};
  const offsets = {U: [0, -1], D: [0, 1], L: [-1, 0], R: [1, 0]};
  const reasons = {time: '耗时决胜', lead_turns: '领先回合数决胜',
    crash: '程序退出', errors: '累计错误', startup: '未就绪'};
  const stageLabels = {prelim: '初赛', finals: '决赛'};
  const eventText = {
    close: event => '闭合轮廓，新领地面值 ' + event.gain,
    cut: () => '切断对手轮廓',
    selfcut: () => '踩到自身轮廓',
    crash: () => '撞上缺陷或出界',
    collide: () => '束斑相撞',
    down: () => '停机校准',
    respawn: () => '在校准区重启',
    bounty: event => (event.comeback ? '逆风截断赏金 +' : '截断赏金 +') + event.total + '（轮廓 ' + event.trail + ' 格）',
    core_spawn: event => '超频晶核在加速区 ' + (event.zone_idx + 1) + ' 标记点刷新',
    core_pickup: () => '拾取超频晶核',
    core_steal: () => '截断夺取超频晶核',
    core_overload: () => '超频晶核到期过载消散',
    core_dissipate: () => '超频晶核消散进入冷却',
    core_bonus: event => '晶核闭合加成 +' + event.bonus,
    end: () => '对局结束'
  };
  let replay, owner, contour, terrain, boostCells, colors;
  let turn = 0;
  let speed = 12;
  let animation = 0;
  let last = 0;

  function validate(data) {
    if (data?.version !== 'v1' || !Object.hasOwn(stageLabels, data.stage)) {
      throw new Error('回放须使用当前赛题规则');
    }
    const {map, init, frames, players, result} = data;
    const size = map?.size;
    const pair = items => Array.isArray(items) && items.length === 2;
    const coordinate = items => pair(items) && items.every(value => Number.isInteger(value) && value >= 0 && value < size);
    const counters = items => pair(items) && items.every(Number.isInteger);
    const grid = (value, pattern) => typeof value === 'string' && value.length === size ** 2 && pattern.test(value);
    const state = record => pair(record?.beams) && record.beams.every(beam =>
      typeof beam?.alive === 'boolean' && Object.hasOwn(direction, beam.dir)) &&
      counters(record.score) && counters(record.lead_turns) && counters(record.time_us);
    if (!Number.isInteger(size) || size < 1 || size > 128 || !Array.isArray(map.terrain) ||
        map.terrain.length !== size || !map.terrain.every(row => typeof row === 'string' && row.length === size && /^[.#*]+$/.test(row)) ||
        !pair(map.calib) || !map.calib.every(pair) || !pair(players) || !state(init) ||
        !grid(init.owner, /^[.01]+$/) || !grid(init.contour, /^[.01]+$/) ||
        !Array.isArray(frames) || result?.turns !== frames.length || ![0, 1, null].includes(result.winner)) {
      throw new Error('回放数据不完整');
    }
    if (!counters(result.lead_turns) || !counters(result.time_us) || !Number.isInteger(data.params?.max_turns)) {
      throw new Error('回放缺少终局计分指标');
    }
    const zones = map.boost_zones;
    const passable = point => coordinate(point) && map.terrain[point[1]][point[0]] !== '#';
    if (!Array.isArray(zones) || zones.length !== 3 || zones.some(zone => !passable(zone?.marker) ||
        !Array.isArray(zone.cells) || !zone.cells.every(passable) ||
        !zone.cells.some(([x, y]) => x === zone.marker[0] && y === zone.marker[1])) ||
        new Set(zones.map(zone => zone.marker.join(','))).size !== zones.length) {
      throw new Error('回放缺少有效的地图加速区');
    }
    if (frames.some((frame, index) => !state(frame) || frame.turn !== index + 1 ||
        !Array.isArray(frame.events) || !Array.isArray(frame.d) || frame.d.some(delta =>
          !Array.isArray(delta) || !Number.isInteger(delta[0]) || delta[0] < 0 || delta[0] >= size ** 2 ||
          !['.', '0', '1'].includes(delta[1]) || !['.', '0', '1'].includes(delta[2])))) {
      throw new Error('回放帧无效');
    }
    return new Set(zones.flatMap(zone => zone.cells.map(([x, y]) => y * size + x)));
  }

  function resetGrid() {
    owner = [...replay.init.owner];
    contour = [...replay.init.contour];
    turn = 0;
  }

  function seek(target) {
    if (target < turn) resetGrid();
    while (turn < target) {
      for (const [index, nextOwner, nextContour] of replay.frames[turn].d) {
        owner[index] = nextOwner;
        contour[index] = nextContour;
      }
      turn += 1;
    }
    render();
  }

  function blend(color, background, alpha) {
    const channels = hex => {
      const digits = hex.slice(1);
      const value = parseInt(digits.length === 3 ? digits.replace(/./g, '$&$&') : digits, 16);
      return [value >> 16 & 255, value >> 8 & 255, value & 255];
    };
    const base = channels(background);
    return 'rgb(' + channels(color).map((value, index) => Math.round(value * alpha + base[index] * (1 - alpha))).join(',') + ')';
  }

  function palette() {
    const css = getComputedStyle(view);
    const read = name => css.getPropertyValue('--' + name).trim();
    const surface = read('surface');
    const sides = [read('blue'), read('red')];
    return {surface, sides, exposed: sides.map(color => blend(color, surface, .72)),
      cell: read('replay-cell'), defect: read('replay-defect'), key: read('replay-key'),
      boost: read('replay-boost'), core: read('replay-core') || '#00b894'};
  }

  function drawBoard(state) {
    const width = Math.round(canvas.clientWidth * (window.devicePixelRatio || 1));
    if (!width) return;
    if (canvas.width !== width || canvas.height !== width) canvas.width = canvas.height = width;
    const context = canvas.getContext('2d');
    const size = replay.map.size;
    const cell = width / size;
    const gap = cell * .07;
    const fill = (color, x, y, length) => {
      context.fillStyle = color;
      context.fillRect(x, y, length, length);
    };
    fill(colors.surface, 0, 0, width);
    for (let index = 0; index < terrain.length; index += 1) {
      const x = (index % size) * cell + gap / 2;
      const y = Math.floor(index / size) * cell + gap / 2;
      const length = cell - gap;
      const tile = terrain[index];
      const seat = owner[index];
      if (tile === '#') {
        fill(colors.defect, x, y, length);
        continue;
      }
      fill(seat === '.' ? colors.cell : colors.exposed[seat], x, y, length);
      if (boostCells.has(index)) {
        context.strokeStyle = colors.boost;
        context.lineWidth = Math.max(1, cell * .14);
        context.strokeRect(x + cell * .1, y + cell * .1, length - cell * .2, length - cell * .2);
      }
      if (tile === '*') fill(colors.key, x + length * .3, y + length * .3, length * .4);
      const trail = contour[index];
      if (trail !== '.') fill(colors.sides[trail], x + length * .23, y + length * .23, length * .54);
    }
    context.lineWidth = Math.max(1.5, cell * .12);
    replay.map.calib.forEach(([x, y], seat) => {
      context.strokeStyle = colors.sides[seat];
      context.strokeRect((x - 1) * cell + 1, (y - 1) * cell + 1, 3 * cell - 2, 3 * cell - 2);
    });
    const core = state.finals?.core;
    if (core && Array.isArray(core.pos) && (core.state === 'forecast' || core.state === 'on_ground')) {
      const cx = (core.pos[0] + .5) * cell;
      const cy = (core.pos[1] + .5) * cell;
      const r = cell * (core.state === 'on_ground' ? .46 : .52);
      context.save();
      context.beginPath();
      context.moveTo(cx, cy - r);
      context.lineTo(cx + r, cy);
      context.lineTo(cx, cy + r);
      context.lineTo(cx - r, cy);
      context.closePath();
      if (core.state === 'on_ground') {
        context.fillStyle = colors.core;
        context.fill();
        context.strokeStyle = colors.surface;
        context.lineWidth = Math.max(1.5, cell * .12);
        context.stroke();
      } else {
        context.setLineDash([Math.max(2, cell * .18), Math.max(2, cell * .14)]);
        context.strokeStyle = colors.core;
        context.lineWidth = Math.max(1.5, cell * .14);
        context.stroke();
      }
      context.restore();
    }
    const [blue, red] = state.beams;
    const sharedCell = blue.alive && red.alive && blue.x === red.x && blue.y === red.y;
    state.beams.forEach((beam, seat) => {
      if (!beam.alive) return;
      const inset = cell * .08;
      const height = cell - 2 * inset;
      const width = sharedCell ? height / 2 : height;
      const x = beam.x * cell + inset + (sharedCell ? seat * width : 0);
      const y = beam.y * cell + inset;
      const [dx, dy] = offsets[beam.dir];
      if (core?.state === 'held' && core.holder === seat) {
        context.save();
        context.strokeStyle = colors.core;
        context.lineWidth = Math.max(2, cell * .18);
        context.strokeRect(beam.x * cell - cell * .08, beam.y * cell - cell * .08, cell * 1.16, cell * 1.16);
        context.restore();
      }
      context.fillStyle = colors.sides[seat];
      context.fillRect(x, y, width, height);
      context.strokeStyle = colors.surface;
      context.strokeRect(x, y, width, height);
      context.fillStyle = colors.surface;
      context.beginPath();
      context.arc(x + width * (.5 + .22 * dx), y + height * (.5 + .22 * dy),
        sharedCell ? cell * .08 : cell * .12, 0, 2 * Math.PI);
      context.fill();
    });
  }

  function renderLegend() {
    const items = [['蓝方图形区', colors.exposed[0]], ['红方图形区', colors.exposed[1]],
      ['基板缺陷', colors.defect], ['关键图形区', colors.key], ['加速区', colors.boost]];
    if (replay?.stage === 'finals') items.push(['超频晶核', colors.core]);
    field('legend').replaceChildren(...items.map(([label, color]) => {
      const marker = document.createElement('i');
      marker.style.backgroundColor = color;
      const item = document.createElement('span');
      item.append(marker, label);
      return item;
    }));
  }

  function renderEvents() {
    const rows = [];
    for (let frame = turn; frame > 0 && rows.length < 12; frame -= 1) {
      const events = replay.frames[frame - 1].events;
      for (let index = events.length - 1; index >= 0 && rows.length < 12; index -= 1) {
        const event = events[index];
        if (!Object.hasOwn(eventText, event.t)) continue;
        const row = document.createElement('li');
        const number = document.createElement('code');
        number.textContent = '#' + frame;
        const side = Object.hasOwn(event, 's') && event.t !== 'end' ? sideNames[event.s] : '';
        row.append(number, (side ? side + ' ' : '') + eventText[event.t](event));
        rows.push(row);
      }
    }
    if (!rows.length) {
      const empty = document.createElement('li');
      empty.textContent = '暂无事件';
      rows.push(empty);
    }
    field('events').replaceChildren(...rows);
  }

  function syncPlayback() {
    if (!replay) return;
    const total = replay.frames.length;
    field('play').textContent = animation ? '暂停' : total > 0 && turn === total ? '重播' : '播放';
    field('play').disabled = field('restart').disabled = slider.disabled = total === 0;
    field('back').disabled = turn === 0;
    field('next').disabled = turn === total;
    slider.value = turn;
  }

  function coreSummary(state) {
    const core = state.finals?.core;
    if (!core) return '';
    if (core.state === 'held') {
      return ' · ' + sideNames[core.holder] + '持有超频晶核（剩 ' + core.hold_left + ' 回合）';
    }
    if (core.state === 'on_ground') {
      return ' · 超频晶核待拾取：加速区 ' + (core.zone_idx + 1) + '（' + core.pos[0] + ', ' + core.pos[1] + '）';
    }
    if (core.state === 'forecast') {
      return ' · 超频晶核预告：加速区 ' + (core.zone_idx + 1) + '（' + core.pos[0] + ', ' + core.pos[1] + '），' + core.respawn_in + ' 回合后刷新';
    }
    return ' · 超频晶核冷却中（' + core.respawn_in + ' 回合后刷新）';
  }

  function render() {
    const state = replay.frames[turn - 1] ?? replay.init;
    drawBoard(state);
    const core = state.finals?.core;
    const bonus = state.finals?.bonus_score;
    sideCards.forEach((card, seat) => {
      const beam = state.beams[seat];
      const status = beam.alive ? '（' + beam.x + ', ' + beam.y + '）向' + direction[beam.dir] :
        '停机校准 · ' + beam.restart_in + ' 回合';
      card.querySelector('[data-score]').textContent = state.score[seat];
      const totals = turn === replay.frames.length ? replay.result : state;
      const bonusPart = Array.isArray(bonus) ? ' · 奖励分 +' + bonus[seat] : '';
      const corePart = core?.state === 'held' && core.holder === seat ? ' · 持晶核(' + core.hold_left + ')' : '';
      const details = bonusPart + corePart + ' · 领先 ' + totals.lead_turns[seat] + ' 回合 · 累计 ' + totals.time_us[seat] + ' 微秒';
      card.querySelector('[data-state]').textContent = status + details;
    });
    field('boost').textContent = '加速区整局可用 · 共 ' + boostCells.size + ' 格' + coreSummary(state);
    field('turn').textContent = '第 ' + turn + ' / ' + replay.frames.length + ' 回合';
    const {winner, reason} = replay.result;
    const result = winner !== null ? sideNames[winner] + '获胜' : reason === 'double_loss' ? '双方判负' : '待裁定';
    field('result').textContent = turn === replay.frames.length ? result + (reasons[reason] ? ' · ' + reasons[reason] : '') : '';
    renderEvents();
    syncPlayback();
  }

  function pause() {
    cancelAnimationFrame(animation);
    animation = 0;
    syncPlayback();
  }

  function tick(now) {
    if (now - last >= 1000 / speed) {
      last = now;
      seek(turn + 1);
    }
    if (turn < replay.frames.length) animation = requestAnimationFrame(tick);
    else pause();
  }

  function play() {
    if (!replay?.frames.length || animation) return;
    if (turn === replay.frames.length) seek(0);
    last = performance.now();
    animation = requestAnimationFrame(tick);
    syncPlayback();
  }

  field('play').addEventListener('click', () => animation ? pause() : play());
  field('restart').addEventListener('click', () => { pause(); seek(0); play(); });
  field('back').addEventListener('click', () => { pause(); seek(turn - 1); });
  field('next').addEventListener('click', () => { pause(); seek(turn + 1); });
  slider.addEventListener('input', () => {
    const target = Number(slider.value);
    pause();
    seek(target);
  });
  for (const button of speeds) button.addEventListener('click', () => {
    speed = Number(button.dataset.speed);
    for (const choice of speeds) choice.setAttribute('aria-pressed', String(choice === button));
  });
  window.addEventListener('resize', () => { if (replay) drawBoard(replay.frames[turn - 1] ?? replay.init); });
  window.matchMedia('(prefers-color-scheme: dark)').addEventListener('change', () => {
    if (!replay) return;
    colors = palette();
    renderLegend();
    render();
  });

  return {
    load(data, label) {
      const cells = validate(data);
      pause();
      replay = data;
      terrain = replay.map.terrain.join('');
      boostCells = cells;
      field('boost').textContent = '加速区整局可用 · 共 ' + cells.size + ' 格';
      resetGrid();
      field('match').textContent = label + ' · ' + replay.map.id + ' · ' + (stageLabels[replay.stage] || replay.stage);
      sideCards.forEach((card, seat) => { card.querySelector('[data-team]').textContent = replay.players[seat]; });
      slider.max = replay.frames.length;
      view.hidden = false;
      colors = palette();
      renderLegend();
      render();
      play();
    },
    clear() {
      pause();
      replay = undefined;
      view.hidden = true;
    }
  };
})();
