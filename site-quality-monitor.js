/* PGM cross-feed quality monitor. Read-only: never rewrites source datasets. */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const HISTORY_LIMIT = 5;
  const runtimeErrors = [];
  let host = null;
  let lastSignature = '';

  function safeArray(value) {
    return Array.isArray(value) ? value : [];
  }

  function jstDate() {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Tokyo', year: 'numeric', month: '2-digit', day: '2-digit'
    }).formatToParts(new Date());
    const part = (type) => parts.find((item) => item.type === type)?.value || '';
    return part('year') + '-' + part('month') + '-' + part('day');
  }

  function parseStamp(value) {
    const raw = String(value || '').trim();
    if (!raw) return NaN;
    const normalized = /^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?$/.test(raw)
      ? raw.replace(' ', 'T') + (raw.length === 16 ? ':00' : '') + '+09:00'
      : raw;
    const stamp = Date.parse(normalized);
    return Number.isFinite(stamp) ? stamp : NaN;
  }

  function stampText(value) {
    const stamp = parseStamp(value);
    if (!Number.isFinite(stamp)) return value ? String(value) : '時刻不明';
    return new Intl.DateTimeFormat('ja-JP', {
      timeZone: 'Asia/Tokyo', month: '2-digit', day: '2-digit',
      hour: '2-digit', minute: '2-digit'
    }).format(new Date(stamp)) + ' JST';
  }

  function ageText(value) {
    const stamp = parseStamp(value);
    if (!Number.isFinite(stamp)) return '';
    const minutes = Math.max(0, Math.floor((Date.now() - stamp) / 60000));
    if (minutes < 60) return minutes + '分前';
    if (minutes < 1440) return Math.floor(minutes / 60) + '時間' + (minutes % 60) + '分前';
    return Math.floor(minutes / 1440) + '日' + Math.floor((minutes % 1440) / 60) + '時間前';
  }

  function feed(title, state, badge, detail, updated, extra) {
    return { title, state, badge, detail, updated: updated || '', extra: extra || '' };
  }

  function collectFeeds() {
    const data = window.PGM_DATA || {};
    const today = jstDate();
    const power = data.power || null;
    const powerAreas = safeArray(power?.areaStatus);
    const powerErrors = powerAreas.filter((item) =>
      item.status === 'error' || (item.fetchState === 'error' && item.status !== 'fallback'));
    const powerCaution = powerAreas.filter((item) =>
      item.status === 'stale' || item.status === 'fallback' || item.status === 'partial');
    const powerOk = powerAreas.filter((item) => item.status === 'ok').length;
    const powerState = !power ? 'idle' : !powerAreas.length ? 'warn'
      : powerErrors.length ? 'bad' : powerCaution.length || powerOk < 9 ? 'warn' : 'good';

    const reserve = data.occto || null;
    const reserveRows = safeArray(reserve?.records);
    const reserveSummaryRows = safeArray(reserve?.areaSummary);
    const reserveCheckRows = reserveSummaryRows.length ? reserveSummaryRows : reserveRows;
    const reserveSlotGroups = new Map();
    reserveCheckRows.forEach((row) => {
      const date = String(row?.targetDate || row?.ts || '').slice(0, 10);
      const rawTime = String(row?.time || '');
      const time = /^\\d{2}:\\d{2}$/.test(rawTime) ? rawTime : String(row?.ts || '').slice(11, 16);
      if (!/^\\d{4}-\\d{2}-\\d{2}$/.test(date) || !/^\\d{2}:\\d{2}$/.test(time)) return;
      const key = date + ' ' + time;
      if (!reserveSlotGroups.has(key)) reserveSlotGroups.set(key, []);
      reserveSlotGroups.get(key).push(row);
    });
    const selectedReserveSlot = String(reserve?.selectedAt || '').slice(0, 16);
    const reserveSlotKeys = [...reserveSlotGroups.keys()].sort();
    const reserveSlotKey = reserveSlotGroups.has(selectedReserveSlot)
      ? selectedReserveSlot
      : reserveSlotKeys.filter((key) => key.startsWith(today)).at(-1) || reserveSlotKeys.at(-1) || '';
    const reserveLatestRows = reserveSlotGroups.get(reserveSlotKey) || [];
    const expectedReserveAreas = new Set([
      '北海道', '東北', '東京', '中部', '北陸', '関西', '中国', '四国', '九州'
    ]);
    const reserveAreas = new Set(reserveLatestRows
      .map((row) => String(row?.area || '').trim())
      .filter((area) => expectedReserveAreas.has(area)));
    const reserveLatestTime = reserveSlotKey ? reserveSlotKey.slice(11) : '';
    const reserveIsToday = reserveSlotKey.startsWith(today);
    const reserveLatestComplete = reserveIsToday &&
      reserveLatestRows.length === expectedReserveAreas.size &&
      reserveAreas.size === expectedReserveAreas.size;
    const reserveState = !reserve ? 'idle' : !reserveRows.length ? 'warn'
      : reserveLatestComplete ? 'good' : 'warn';

    const mix = data.generationMix || null;
    const mixAreas = safeArray(mix?.areaStatus);
    const mixErrors = mixAreas.filter((item) => ['error', 'failed'].includes(String(item.status || '').toLowerCase()));
    const mixCaution = mixAreas.filter((item) => ['stale', 'fallback', 'partial'].includes(String(item.status || '').toLowerCase()));
    const mixOfficial = mixAreas.filter((item) => item.sourceType === 'official').length;
    const mixLatest = safeArray(mix?.latestByArea);
    const fuelMismatch = mixLatest.filter((item) =>
      item?.qualityCheck?.fuelBreakdownStatus === 'mismatch').length;
    const fuelIncomplete = mixLatest.filter((item) =>
      item?.generation == null && item?.sourceType === 'official').length;
    const demandCrossCheck = mix?.demandCrossCheck || {};
    const demandReview = Number.isFinite(Number(demandCrossCheck.review))
      ? Number(demandCrossCheck.review) : 0;
    const revisionCount = safeArray(mix?.newRevisionChanges).length;
    const mixReview = fuelMismatch + demandReview + fuelIncomplete;
    const mixState = !mix ? 'idle' : !mixAreas.length ? 'warn'
      : mixErrors.length ? 'bad'
      : mixCaution.length || mixAreas.length < 9 || mixReview ? 'warn' : 'good';

    const unit = data.occtoGeneration || null;
    const unitRows = safeArray(unit?.records);
    const unitComplete = unitRows.filter((row) => row?.complete === true && row?.generation != null).length;
    const unitRatio = unitRows.length ? unitComplete / unitRows.length : 0;
    const unitState = !unit ? 'idle' : !unitRows.length || unit.status === 'error' ? 'bad'
      : unit.status === 'stale' || unitRatio < 0.999 ? 'warn' : 'good';

    const solar = data.solar || null;
    const solarAreas = safeArray(solar?.areas);
    const solarOk = solarAreas.filter((item) =>
      item.available && (item.fetchState === 'success' || (!item.fetchState && item.fetchStatus === 'ok'))).length;
    const solarPrevious = solarAreas.filter((item) => item.available && item.fetchState === 'error').length;
    const solarStale = solarAreas.filter((item) => item.fetchStatus === 'stale' && item.fetchState !== 'error').length;
    const solarFailed = solarAreas.filter((item) =>
      !item.available || ['error', 'unparsed'].includes(String(item.fetchStatus || ''))).length;
    const solarState = !solar ? 'idle' : !solarAreas.length ? 'warn'
      : solarFailed ? 'warn' : solarStale || solarPrevious || solarOk < solarAreas.length ? 'warn' : 'good';

    const imbalance = data.imbalanceIndex || null;
    const imbalanceDates = safeArray(imbalance?.availableDates);
    const imbalanceState = !imbalance ? 'idle' : imbalanceDates.length ? 'good' : 'warn';

    const weather = window.PGM_WEATHER_DATA || null;
    const weatherProviders = Object.entries(weather?.providers || {});
    const weatherOk = weatherProviders.filter(([, item]) =>
      String(item?.status || '').toLowerCase() === 'ok');
    const weatherPartial = weatherProviders.filter(([, item]) =>
      String(item?.status || '').toLowerCase() === 'partial');
    const weatherStale = weatherProviders.filter(([, item]) =>
      String(item?.status || '').toLowerCase() === 'stale');
    const weatherErrors = weatherProviders.filter(([, item]) =>
      String(item?.status || '').toLowerCase() === 'error');
    const weatherUnconfigured = weatherProviders.filter(([, item]) =>
      ['not_configured', 'contract_required'].includes(String(item?.status || '').toLowerCase()));
    const weatherActive = weatherOk.length + weatherPartial.length + weatherStale.length;
    const weatherNeedsReview = weatherPartial.length > 0 || weatherStale.length > 0 ||
      weatherUnconfigured.length > 0 || weatherOk.length === 0;
    const weatherState = !weather ? 'idle' : weatherErrors.length ? 'bad'
      : weatherNeedsReview ? 'warn' : 'good';
    const weatherPendingNames = weatherUnconfigured.map(([id, item]) => item?.name || id);


    const feeds = [
      feed('9エリア需給実績', powerState,
        power ? (powerErrors.length ? '取得エラー' : powerCaution.length || powerOk < 9 ? '一部要確認' : '取得正常') : '未読込',
        power ? (powerOk + ' / 9 エリア正常' +
          (powerErrors.length ? ' ・エラー ' + powerErrors.length : '') +
          (powerCaution.length ? ' ・更新待ち等 ' + powerCaution.length : '') +
          ' ・レコード ' + safeArray(power.records).length + '件') : '需給データを読み込み中',
        power?.updated, power?.source || '一般送配電事業者の公開実績'),

      feed('OCCTO広域予備率', reserveState,
        !reserve ? '未読込' : !reserveRows.length ? 'データなし'
          : reserveLatestComplete ? '最新コマ9エリア完備' : '最新コマ欠損・要確認',
        reserve ? (reserveRows.length.toLocaleString('ja-JP') + '件 ・最新対象 ' +
          (reserveSlotKey || '時刻不明') + ' ・同一コマ ' +
          reserveAreas.size + ' / 9 エリア' +
          (reserveLatestRows.length !== reserveAreas.size ? ' ・重複／対象外行あり' : '') +
          (!reserveIsToday ? ' ・当日データ未確認' : '')) :
          '広域予備率データを読み込み中',
        reserve?.updated, '最新対象コマを基準に9エリアの完全性を照合'),

      feed('電源構成・発電内訳', mixState,
        mix ? (mixErrors.length ? '取得エラー' : mixCaution.length || mixReview ? '一部要確認' : '取得正常') : '未読込',
        mix ? (mixOfficial + ' / ' + mixAreas.length + ' エリアが公式ソース' +
          (mixCaution.length ? ' ・古い／代替 ' + mixCaution.length : '') +
          (fuelMismatch ? ' ・燃料内訳不一致 ' + fuelMismatch : '') +
          (fuelIncomplete ? ' ・発電合計未算出 ' + fuelIncomplete : '') +
          (demandReview ? ' ・需要照合要確認 ' + demandReview : '') +
          (revisionCount ? ' ・公表値修正 ' + revisionCount : '') +
          (mixErrors.length ? ' ・エラー ' + mixErrors.length : '')) :
          '全国概況・エリア需給の初期読込を確認中',
        mix?.updated, '対象時刻・公表時刻・取得時刻を分離して管理'),

      feed('OCCTOユニット別発電実績', unitState,
        !unit ? '未読込' : unit.status === 'error' ? '取得エラー' :
          unitRatio < 0.999 ? '未完了ユニットあり' : '完全値あり',
        unit ? ('公開対象 ' + (unit.targetDateFrom || '—') + ' ～ ' + (unit.targetDateTo || '—') +
          ' ・完全レコード ' + unitComplete.toLocaleString('ja-JP') + ' / ' +
          unitRows.length.toLocaleString('ja-JP') + '件') : '発電ユニット実績を読み込み中',
        unit?.fetchedAt || unit?.lastAttemptAt || unit?.updatedAt,
        unit ? ('取得状態 ' + (unit.status || '不明') +
          (unit.warning ? ' ・' + unit.warning : '')) : '未取得と未公表を混同しない'),

      feed('再エネ出力制御見通し', solarState,
        !solar ? '未読込' : solarFailed ? '未取得あり' :
          solarPrevious || solarStale ? '前回値・更新待ちあり' : '取得正常',
        solar ? ('公式取得成功 ' + solarOk + ' / ' + solarAreas.length +
          (solarPrevious ? ' ・前回値 ' + solarPrevious : '') +
          (solarStale ? ' ・公表更新待ち ' + solarStale : '') +
          (solarFailed ? ' ・未取得 ' + solarFailed : '')) :
          '「太陽光抑制」タブを開くと取得します',
        solar?.updated, '各社の公表ステータスを表示。数値予測ではありません'),

      feed('インバランス価格データ', imbalanceState,
        !imbalance ? '未読込' : imbalanceDates.length ? '取得済み' : 'データなし',
        imbalance ? ('利用可能日 ' + imbalanceDates.length + '日' +
          (imbalance.updated ? ' ・索引更新 ' + stampText(imbalance.updated) : '')) :
          '「インバランス価格」タブを開くと取得します',
        imbalance?.updated, '月別データは選択時に読み込み'),

      feed('気象データ・外部API', weatherState,
        !weather ? '未読込' : weatherErrors.length ? '取得エラー'
          : weatherPartial.length || weatherStale.length ? '一部欠損・更新遅延'
          : weatherUnconfigured.length ? '未接続あり'
          : weatherOk.length ? '取得正常' : '有効な情報源なし',
        weather ? ('正常 ' + weatherOk.length + ' / 一部欠損 ' + weatherPartial.length +
          ' / 更新遅延 ' + weatherStale.length + ' / エラー ' + weatherErrors.length +
          ' / 未接続 ' + weatherUnconfigured.length + '（全 ' + weatherProviders.length + ' 情報源）') :
          'weather.json と気象データ取得処理を確認中',
        weather?.updatedAt,
        weatherPendingNames.length ? ('接続待ち：' + weatherPendingNames.join('・')) :
          'partial／staleは正常扱いせず、取得状態を分離'),
      feed('ブラウザ実行診断', runtimeErrors.length ? 'bad' : 'good',
        runtimeErrors.length ? '例外 ' + runtimeErrors.length + '件' : '検出なし',
        runtimeErrors.length ? runtimeErrors[0].message : 'このページを開いてからのJavaScript例外・未処理Promise拒否',
        '', runtimeErrors.length ? runtimeErrors[0].at : 'エラー監視を継続中')
    ];
    return feeds;
  }

  function ensureHost() {
    if (host?.isConnected) return host;
    const anchor = $('qualityAreas');
    if (!anchor) return null;
    host = document.createElement('section');
    host.id = 'qualityFeedMonitor';
    host.className = 'quality-feed-monitor';
    host.setAttribute('aria-labelledby', 'qualityFeedTitle');
    host.innerHTML =
      '<div class="quality-feed-head">' +
        '<div><h3 id="qualityFeedTitle">データソース横断・実行品質</h3>' +
        '<p>取得成功時刻、対象データ時刻、公式／代替ソースを分けて表示します。未読込は取得失敗を意味しません。</p></div>' +
        '<span id="qualityFeedUpdated" class="quality-feed-updated">照合中</span>' +
      '</div><div id="qualityFeedGrid" class="quality-feed-grid"></div>';
    anchor.insertAdjacentElement('afterend', host);
    return host;
  }

  function render() {
    if (document.visibilityState === 'hidden') return;
    const root = ensureHost();
    if (!root) return;
    const feeds = collectFeeds();
    const signature = feeds.map((item) =>
      [item.title, item.state, item.badge, item.detail, item.updated, item.extra].join('|')).join('::');
    if (signature === lastSignature) {
      const stamp = $('qualityFeedUpdated');
      if (stamp) stamp.textContent = '最終照合 ' + new Date().toLocaleTimeString('ja-JP', {
        timeZone: 'Asia/Tokyo', hour: '2-digit', minute: '2-digit'
      });
      return;
    }
    lastSignature = signature;
    const grid = $('qualityFeedGrid');
    if (!grid) return;
    grid.replaceChildren();
    feeds.forEach((item) => {
      const card = document.createElement('article');
      card.className = 'quality-feed-card';
      card.dataset.state = item.state;
      const heading = document.createElement('div');
      heading.className = 'quality-feed-card-head';
      const title = document.createElement('b');
      title.textContent = item.title;
      const badge = document.createElement('span');
      badge.className = 'quality-feed-badge';
      badge.textContent = item.badge;
      heading.append(title, badge);
      const detail = document.createElement('p');
      detail.textContent = item.detail;
      const meta = document.createElement('small');
      const updated = item.updated ? '更新 ' + stampText(item.updated) +
        (ageText(item.updated) ? '（' + ageText(item.updated) + '）' : '') : '更新時刻 未取得';
      meta.textContent = updated + (item.extra ? ' · ' + item.extra : '');
      card.append(heading, detail, meta);
      grid.appendChild(card);
    });
    const stamp = $('qualityFeedUpdated');
    if (stamp) stamp.textContent = '最終照合 ' + new Date().toLocaleTimeString('ja-JP', {
      timeZone: 'Asia/Tokyo', hour: '2-digit', minute: '2-digit'
    });
  }

  function rememberRuntimeError(message) {
    const normalized = String(message || '不明な実行エラー').replace(/\s+/g, ' ').slice(0, 220);
    const now = Date.now();
    const previous = runtimeErrors[0];
    if (previous && previous.message === normalized && now - previous.stamp < 2000) return;
    runtimeErrors.unshift({
      message: normalized,
      stamp: now,
      at: new Date(now).toLocaleTimeString('ja-JP', {
        timeZone: 'Asia/Tokyo', hour: '2-digit', minute: '2-digit', second: '2-digit'
      })
    });
    runtimeErrors.length = Math.min(runtimeErrors.length, HISTORY_LIMIT);
    lastSignature = '';
    render();
  }

  window.addEventListener('error', (event) => {
    if (event?.message) rememberRuntimeError(event.message);
    else if (event?.error?.message) rememberRuntimeError(event.error.message);
  });
  window.addEventListener('unhandledrejection', (event) => {
    const reason = event?.reason;
    rememberRuntimeError(reason?.message || reason || '未処理Promise拒否');
  });
  window.addEventListener('pgm:data-updated', render);
  window.addEventListener('pgm:weather-updated', render);
  window.addEventListener('pgm:occto-slot-updated', render);
  window.addEventListener('focus', render);
  document.addEventListener('visibilitychange', render);
  document.getElementById('mainTabs')?.addEventListener('click', () => {
    window.setTimeout(render, 0);
  });

  render();
  window.setInterval(render, 60000);
})();