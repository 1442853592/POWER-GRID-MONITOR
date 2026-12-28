/* Weather-assisted 72-hour demand forecast view. */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const AREAS = ['北海道', '東北', '東京', '中部', '北陸', '関西', '中国', '四国', '九州'];
  const state = { payload: null, planAudit: null, planAuditError: '', compareIndex: null, comparePayload: null, compareDate: '', compareLead: '1-24h', compareError: '', area: '東京', hours: 24, loading: false, lastLoad: 0, error: '' };
  const number = (value, digits = 1) => {
    const n = Number(value);
    return Number.isFinite(n) ? n.toLocaleString('ja-JP', {
      minimumFractionDigits: digits, maximumFractionDigits: digits
    }) : '—';
  };
  const stampLabel = (value) => {
    const text = String(value || '');
    const match = text.match(/^(\d{4})-(\d{2})-(\d{2})T?(\d{2}):(\d{2})/);
    return match ? match[2] + '/' + match[3] + ' ' + match[4] + ':' + match[5] : text || '—';
  };
  const setText = (id, value) => {
    const node = $(id);
    if (node) node.textContent = value == null ? '—' : String(value);
  };
  const currentArea = () => state.payload?.areas?.find((row) => row.area === state.area) || null;

  function showMessage(message, isError = false) {
    const node = $('dfStatus');
    if (!node) return;
    node.textContent = message;
    node.dataset.state = isError ? 'error' : 'normal';
  }

  function populateAreaSelect() {
    const select = $('dfAreaSelect');
    if (!select || !state.payload) return;
    const available = state.payload.areas.filter((row) => AREAS.includes(row.area));
    if (!available.some((row) => row.area === state.area)) {
      state.area = available.some((row) => row.area === '東京') ? '東京' : (available[0]?.area || '東京');
    }
    select.replaceChildren();
    available.forEach((row) => {
      const option = document.createElement('option');
      option.value = row.area;
      option.textContent = row.area;
      select.appendChild(option);
    });
    select.value = state.area;
  }

  function drawChart(historyRows, forecastRows) {
    const canvas = $('dfChart');
    if (!canvas) return;
    const rect = canvas.getBoundingClientRect();
    const width = Math.max(300, Math.floor(rect.width || 600));
    const height = Math.max(220, Math.floor(rect.height || 300));
    const ratio = Math.min(2, window.devicePixelRatio || 1);
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const ctx = canvas.getContext('2d');
    if (!ctx) return;
    ctx.scale(ratio, ratio);
    ctx.clearRect(0, 0, width, height);

    const actual = Array.isArray(historyRows) ? historyRows : [];
    const forecasts = Array.isArray(forecastRows) ? forecastRows : [];
    canvas.dataset.historyPoints = String(actual.length);
    canvas.dataset.forecastPoints = String(forecasts.length);
    const points = [...actual, ...forecasts];
    const values = [
      ...actual.map((row) => Number(row.demand)),
      ...forecasts.flatMap((row) => [
        Number(row.predictedDemand), Number(row.lowerBound), Number(row.upperBound)
      ])
    ].filter(Number.isFinite);
    if (!values.length) {
      ctx.fillStyle = '#9bb0c4';
      ctx.font = '12px system-ui';
      ctx.fillText('予測データがありません', 16, 28);
      return;
    }
    const minValue = Math.max(0, Math.floor(Math.min(...values) * 0.94 / 10) * 10);
    const maxValue = Math.ceil(Math.max(...values) * 1.04 / 10) * 10;
    const span = Math.max(10, maxValue - minValue);
    const pad = { left: 58, right: 14, top: 16, bottom: 38 };
    const plotW = width - pad.left - pad.right;
    const x = (index) => pad.left + (points.length <= 1 ? 0 : (index / (points.length - 1)) * plotW);
    const y = (value) => pad.top + (1 - (value - minValue) / span) * (height - pad.top - pad.bottom);

    ctx.font = '10px system-ui';
    ctx.textAlign = 'right';
    ctx.textBaseline = 'middle';
    for (let tick = 0; tick <= 4; tick++) {
      const value = minValue + span * tick / 4;
      const yy = y(value);
      ctx.strokeStyle = 'rgba(148,166,186,.16)';
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pad.left, yy);
      ctx.lineTo(width - pad.right, yy);
      ctx.stroke();
      ctx.fillStyle = '#95a9bd';
      ctx.fillText(number(value, 0), pad.left - 8, yy);
    }

    const labelsEvery = points.length <= 48 ? 6 : 12;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    points.forEach((row, index) => {
      if (index % labelsEvery !== 0 && index !== points.length - 1) return;
      const xx = x(index);
      ctx.strokeStyle = 'rgba(148,166,186,.10)';
      ctx.beginPath();
      ctx.moveTo(xx, pad.top);
      ctx.lineTo(xx, height - pad.bottom);
      ctx.stroke();
      ctx.fillStyle = '#95a9bd';
      ctx.fillText(stampLabel(row.time).replace(/^\d{2}\/\d{2} /, ''), xx, height - pad.bottom + 9);
    });

    const boundaryX = x(Math.max(0, actual.length - 0.5));
    if (actual.length && forecasts.length) {
      ctx.save();
      ctx.setLineDash([3, 4]);
      ctx.strokeStyle = 'rgba(148,166,186,.55)';
      ctx.beginPath();
      ctx.moveTo(boundaryX, pad.top);
      ctx.lineTo(boundaryX, height - pad.bottom);
      ctx.stroke();
      ctx.restore();
    }

    if (forecasts.length) {
      ctx.beginPath();
      forecasts.forEach((row, index) => {
        const value = Number(row.upperBound);
        if (!Number.isFinite(value)) return;
        const xx = x(actual.length + index), yy = y(value);
        if (index === 0) ctx.moveTo(xx, yy); else ctx.lineTo(xx, yy);
      });
      for (let index = forecasts.length - 1; index >= 0; index--) {
        const value = Number(forecasts[index].lowerBound);
        if (!Number.isFinite(value)) continue;
        ctx.lineTo(x(actual.length + index), y(value));
      }
      ctx.closePath();
      ctx.fillStyle = 'rgba(104,182,217,.16)';
      ctx.fill();
    }

    if (actual.length) {
      ctx.beginPath();
      actual.forEach((row, index) => {
        const value = Number(row.demand);
        if (!Number.isFinite(value)) return;
        const xx = x(index), yy = y(value);
        if (index === 0) ctx.moveTo(xx, yy); else ctx.lineTo(xx, yy);
      });
      ctx.strokeStyle = '#b7c6d8';
      ctx.lineWidth = 2;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.setLineDash([5, 4]);
      ctx.stroke();
      ctx.setLineDash([]);
    }

    if (forecasts.length) {
      ctx.beginPath();
      forecasts.forEach((row, index) => {
        const value = Number(row.predictedDemand);
        if (!Number.isFinite(value)) return;
        const xx = x(actual.length + index), yy = y(value);
        if (index === 0) ctx.moveTo(xx, yy); else ctx.lineTo(xx, yy);
      });
      ctx.strokeStyle = '#68b6d9';
      ctx.lineWidth = 2.5;
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';
      ctx.stroke();

      const peak = forecasts.reduce((best, row) =>
        !best || Number(row.predictedDemand) > Number(best.predictedDemand) ? row : best, null);
      if (peak) {
        const index = forecasts.indexOf(peak);
        ctx.beginPath();
        ctx.arc(x(actual.length + index), y(Number(peak.predictedDemand)), 4, 0, Math.PI * 2);
        ctx.fillStyle = '#e6f4ff';
        ctx.fill();
        ctx.strokeStyle = '#2c8bb6';
        ctx.lineWidth = 2;
        ctx.stroke();
      }
    }
  }

  function addCell(row, value, className = '') {
    const cell = document.createElement('td');
    if (className) cell.className = className;
    cell.textContent = value;
    row.appendChild(cell);
  }

  function renderTable(rows) {
    const body = $('dfRows');
    if (!body) return;
    body.replaceChildren();
    rows.forEach((item) => {
      const row = document.createElement('tr');
      addCell(row, stampLabel(item.time));
      addCell(row, number(item.predictedDemand), 'num');
      addCell(row, number(item.lowerBound), 'num');
      addCell(row, number(item.upperBound), 'num');
      addCell(row, item.temperature == null ? '—' : number(item.temperature) + '℃', 'num');
      addCell(row, item.precipitationProbability == null ? '—' : number(item.precipitationProbability, 0) + '%', 'num');
      addCell(row, item.weatherDisagreementC == null ? '—' : number(item.weatherDisagreementC, 1) + '℃', 'num');
      body.appendChild(row);
    });
    if (!rows.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 7;
      cell.textContent = '表示できる予測データがありません';
      row.appendChild(cell);
      body.appendChild(row);
    }
    setText('dfTableCount', rows.length + '時間');
  }

  function render() {
    if (!state.payload) return;
    populateAreaSelect();
    const area = currentArea();
    if (!area) return;
    const allRows = Array.isArray(area.forecasts) ? area.forecasts : [];
    const rows = allRows.slice(0, state.hours);
    const peak = rows.reduce((best, row) =>
      !best || Number(row.predictedDemand) > Number(best.predictedDemand) ? row : best, null);
    const low = rows.reduce((best, row) =>
      !best || Number(row.predictedDemand) < Number(best.predictedDemand) ? row : best, null);
    const validation = area.validation || {};
    const mape = validation.mape == null ? NaN : Number(validation.mape);
    const mae = validation.mae == null ? NaN : Number(validation.mae);
    const wape = validation.wape == null ? NaN : Number(validation.wape);
    const smape = validation.smape == null ? NaN : Number(validation.smape);
    const bias = validation.bias == null ? NaN : Number(validation.bias);
    const baselineSkill = validation.skillVsCalendarMaePercent == null ? NaN : Number(validation.skillVsCalendarMaePercent);
    const validationReason = validation.reason || '必要な履歴・検証foldが不足しています';
    const temperatures = rows.filter((row) => row.temperature != null).map((row) => Number(row.temperature)).filter(Number.isFinite);
    const humidities = rows.filter((row) => row.relativeHumidity != null).map((row) => Number(row.relativeHumidity)).filter(Number.isFinite);

    setText('dfLatestDemand', area.lastActualDemand == null ? '—' : number(area.lastActualDemand) + ' 万kW');
    setText('dfLatestTime', '対象時刻 ' + stampLabel(area.lastActualTime));
    setText('dfPeakDemand', peak ? number(peak.predictedDemand) + ' 万kW' : '—');
    setText('dfPeakTime', peak ? stampLabel(peak.time) : '発生時刻 —');
    setText('dfLowDemand', low ? number(low.predictedDemand) + ' 万kW' : '—');
    setText('dfLowTime', low ? stampLabel(low.time) : '発生時刻 —');
    setText('dfAccuracy', Number.isFinite(mape) ? number(mape, 1) + '%' : '検証中');
    const rmse = validation.rmse == null ? NaN : Number(validation.rmse);
    const intervalRadius = rows.filter((row) => Number.isFinite(Number(row.conformalError90))).map((row) => Number(row.conformalError90));
    const avgRadius = intervalRadius.length ? intervalRadius.reduce((sum, value) => sum + value, 0) / intervalRadius.length : NaN;
    const intervalCalibration = validation.intervalCalibration || {};
    const observedCoverage = intervalCalibration.observedCoverage == null ? NaN : Number(intervalCalibration.observedCoverage) * 100;
    const coverageText = Number.isFinite(observedCoverage) ? ' · 過去被覆率 ' + number(observedCoverage, 0) + '%' : ' · 過去被覆率は検証データ不足';
    const skillText = Number.isFinite(baselineSkill) ? ' · 暦基準比MAE ' + (baselineSkill >= 0 ? '改善 ' : '悪化 ') + number(Math.abs(baselineSkill), 1) + '%' : '';
    setText('dfAccuracyNote', Number.isFinite(mae) ? 'MAE ' + number(mae, 1) + ' / RMSE ' + number(rmse, 1) + ' 万kW · WAPE ' + (Number.isFinite(wape) ? number(wape, 2) + '%' : '—') + ' · sMAPE ' + (Number.isFinite(smape) ? number(smape, 2) + '%' : '—') + skillText + ' · 平均偏差 ' + (Number.isFinite(bias) ? (bias > 0 ? '+' : '') + number(bias, 1) + ' 万kW' : '—') + ' · 目標90%幅 ±' + number(avgRadius, 1) + coverageText + ' · ' + (validation.folds || 0) + '回検証' : '検証用の過去データが不足' + coverageText);
    setText('dfTempRange', temperatures.length ? number(Math.min(...temperatures)) + '〜' + number(Math.max(...temperatures)) + '℃' : '気温データなし');
    setText('dfWeatherFit', area.weatherCalibrated ? '多要素学習済み' : '学習データ蓄積中');
    setText('dfHumidityRange', humidities.length ? number(Math.min(...humidities), 0) + '〜' + number(Math.max(...humidities), 0) + '%' : 'データなし');
    setText('dfWeatherVariables', (state.payload.model?.weatherVariables || []).length + '項目');
    const coverageDetail = area.validation?.historyCoverage || {};
    const historyCoverage = Number(coverageDetail.overallCoveragePercent);
    const historyLabel = number(area.historyDays || 0, 0) + '日分 / ' + number(area.historyHours || 0, 0) + '時間値';
    const sourceCounts = coverageDetail.sourceCounts || {};
    const officialHours = Number(sourceCounts['TSO official native archive'] || 0);
    const currentHours = Number(sourceCounts['TSO/current archive'] || 0);
    const occtoHours = Number(sourceCounts.OCCTO || 0);
    const historyStart = coverageDetail.firstTime || area.historyStartTime || '';
    const historyEnd = coverageDetail.lastTime || area.historyEndTime || '';
    const historyRange = historyStart && historyEnd
      ? ' · 期間 ' + stampLabel(historyStart) + '〜' + stampLabel(historyEnd)
      : ' · 期間 未取得';
    const sourceLabel = ' · 学習元 公式実績 ' + number(officialHours, 0) +
      ' / 現行履歴 ' + number(currentHours, 0) + ' / OCCTO ' + number(occtoHours, 0) + '時間値';
    setText('dfHistoryDays', historyLabel + historyRange + sourceLabel +
      (Number.isFinite(historyCoverage) ? ' · カバー率 ' + number(historyCoverage, 1) + '%' : ''));
    setText('dfTrend', number(area.trendAdjustmentPercent || 0, 1) + '%');
    const horizonText = Object.entries(validation.byHorizon || {}).map(([key, value]) => key + ' MAPE ' + (value.mape == null ? '—' : number(value.mape, 1) + '%')).join(' / ');
    const weatherValidation = validation.weatherValidation || {};
    const weatherValidationText = validation.status === 'validated'
      ? ' 気象入力検証：過去予報履歴 ' + (weatherValidation.forecastVintageFolds || 0) + '回 / 因果的な過去気象推定 ' + (weatherValidation.causalClimatologyFolds || 0) + '回。将来の実測気象は参照していません。'
      : ' 気象入力のバックテストも、需要履歴不足のため未確定です。';
    setText('dfValidation', validation.status === 'validated'
      ? '時系列順の72時間ローリング検証。' + (validation.folds || 0) + '回 / ' + (validation.samples || 0) + '時間。MAE ' + number(mae, 1) + ' 万kW / RMSE ' + number(rmse, 1) + ' 万kW / MAPE ' + number(mape, 1) + '% / sMAPE ' + (Number.isFinite(smape) ? number(smape, 2) + '%' : '—') + ' / WAPE ' + (Number.isFinite(wape) ? number(wape, 2) + '%' : '—') + '。暦基準モデル比MAE ' + (Number.isFinite(baselineSkill) ? (baselineSkill >= 0 ? '改善 ' : '悪化 ') + number(Math.abs(baselineSkill), 1) + '%' : '比較不能') + ' / 平均偏差 ' + (Number.isFinite(bias) ? (bias > 0 ? '+' : '') + number(bias, 1) + ' 万kW' : '—') + '。過去foldだけで作った90%目標区間の被覆率 ' + (Number.isFinite(observedCoverage) ? number(observedCoverage, 0) + '%' : '検証サンプル不足') + '。90%は目標であり保証値ではありません。' + (validation.distributionShiftDetected ? ' 直近の誤差増加を検知し、短期データの比重を引き上げています。' : '') + (horizonText ? ' 予測先別：' + horizonText + '。' : '') + weatherValidationText
      : 'バックテスト未確定：' + validationReason + '。実績が蓄積し、全72時間帯の欠損条件を満たすまでは予測値・予測幅を参考値として扱います。' + weatherValidationText);
    const summary = $('dfModelSummary');
    if (summary) {
      const names = {calendar:'日種別・暦', lag:'前日・前週ラグ', ridge:'気象・需要回帰', haida:'灰田式24時刻回帰', lightgbm:'LightGBM決定木'};
      const keys = ['calendar','lag','ridge','haida','lightgbm'];
      const weights = area.modelWeights || validation.ensembleWeights || {};
      const mix = keys.map((key) => names[key] + ' ' + (Number.isFinite(Number(weights[key])) ? number(Number(weights[key]) * 100, 0) + '%' : '—')).join(' / ');
      const candidates = validation.candidateMetrics || {};
      const candidateText = keys.map((key) => {
        const item = candidates[key];
        return names[key] + ' ' + (item?.mape == null ? '検証待ち' : 'MAPE ' + number(item.mape, 1) + '% / WAPE ' + (item.wape == null ? '—' : number(item.wape, 2) + '%'));
      }).join(' · ');
      const horizonWeights = area.modelWeightsByHorizon || validation.weightsByHorizon || {};
      const horizonMix = Object.entries(horizonWeights).map(([horizon, values]) => {
        const winner = keys.reduce((best, key) => Number(values?.[key] || 0) > Number(values?.[best] || 0) ? key : best, keys[0]);
        return horizon + '：' + names[winner] + ' ' + number(Number(values?.[winner] || 0) * 100, 0) + '%';
      }).join(' / ');
      const regimeLabels = {normal:'通常', cold:'寒冷', hot:'高温', holiday:'祝日・祝前'};
      const activeRegime = area.forecasts?.[0]?.modelRegime;
      const regimeNote = activeRegime ? '先頭予測の状態区分：' + (regimeLabels[activeRegime] || activeRegime) + '。' : '';
      const fallbackModel = validation.productionFallbackModel;
      const fallbackNote = validation.productionFallback
        ? 'アンサンブルは暦基準を上回らず、単独候補「' + (names[fallbackModel] || fallbackModel || '暦モデル') + '」へ切替。'
        : '';
      const adaptiveMsp = validation.adaptiveEnsembleMetrics?.mape;
      const adaptiveNote = validation.productionFallback && adaptiveMsp != null
        ? '未採用アンサンブルMAPE ' + number(adaptiveMsp, 1) + '%。'
        : '';
      const trendForm = area.haidaTrendForm === 'multiplicative' ? '乗法トレンド型' : (area.haidaTrendForm === 'additive' ? '加法トレンド型' : '未学習（実績不足）');
      const haidaMetrics = area.haidaSelectionMetrics || {};
      const haidaSelection = '灰田式の内側時系列検証：加法 ' + (haidaMetrics.additive == null ? '—' : number(haidaMetrics.additive, 1) + ' MAE') + ' / 乗法 ' + (haidaMetrics.multiplicative == null ? '—' : number(haidaMetrics.multiplicative, 1) + ' MAE') + '。採用 ' + trendForm + '。時刻別最低学習120件。';
      const ridgeInfo = area.ridgeTrainingSamples ? 'リッジ回帰学習 ' + number(area.ridgeTrainingSamples, 0) + '件 / 特徴量 ' + number(area.ridgeFeatureCount || 0, 0) + '個。' : 'リッジ回帰は実績蓄積中。';
      summary.textContent = fallbackNote + adaptiveNote + '採用配分：' + mix + '。候補別精度：' + candidateText + '。予測先別：' + (horizonMix || '検証待ち') + '。' + ridgeInfo + regimeNote + haidaSelection + '灰田式は P=(WE+DTW+TR)×DTH または P=(WE+DTW)×TR×DTH を時刻別に比較し、気温・湿度・日射・先行72時間の平均気温・曜日成分を分離します。通常・寒冷・高温・祝日で十分な検証サンプルがある区分は配分を条件別に調整します。';
    }
    const warning = $('dfAreaWarning');
    if (warning) {
      warning.hidden = !area.warning;
      warning.textContent = area.warning || '';
    }
    const badge = $('dfModelBadge');
    if (badge) {
      const confidenceLabel = area.confidence === 'high' ? '信頼度 高' : (area.confidence === 'medium' ? '信頼度 中' : '信頼度 低');
      const modelLabel = area.weatherCalibrated ? '複数気象要素 学習済み' : '気象学習データ蓄積中';
      badge.textContent = confidenceLabel + ' · ' + modelLabel;
      badge.dataset.state = area.confidence === 'high' || area.confidence === 'medium' ? 'ready' : 'partial';
      badge.setAttribute('aria-label', confidenceLabel + '。' + modelLabel);
    }
    const generated = stampLabel(state.payload.generatedAt);
    showMessage('更新 ' + generated + ' JST · 予測 ' + state.payload.horizonHours + '時間 · ' + (area.historyDays || 0) + '日分の需要履歴');
    const historyRows = Array.isArray(area.history) ? area.history.slice(-48) : [];
    drawChart(historyRows, rows);
    renderTable(rows);
    renderForecastComparison();
    document.querySelectorAll('.df-horizon').forEach((button) => {
      const selected = Number(button.dataset.hours) === state.hours;
      button.classList.toggle('is-active', selected);
      button.setAttribute('aria-pressed', String(selected));
    });
  }


  function renderPlanAudit() {
    const statusNode = $('dfPlanAuditStatus');
    const summaryNode = $('dfPlanAuditSummary');
    const grid = $('dfPlanAuditAreas');
    const noteNode = $('dfPlanAuditNote');
    if (!grid || !summaryNode) return;
    const report = state.planAudit;
    if (!report) {
      if (statusNode) statusNode.textContent = state.planAuditError ? '解析データ未取得' : '解析データを読み込み中';
      summaryNode.textContent = state.planAuditError || 'OCCTO 02の照合レポートを読み込んでいます。';
      grid.replaceChildren();
      const empty = document.createElement('div');
      empty.className = 'df-plan-audit-empty';
      empty.textContent = '照合レポートがまだありません。';
      grid.appendChild(empty);
      if (noteNode) noteNode.textContent = 'この診断は02計画需要と実績の一致区間だけを比較します。02の保存版は発表時点の履歴版と異なる可能性があるため、現行予測モデルには自動投入しません。';
      return;
    }
    const coverage = report.planCoverage || {};
    const actual = report.actualCoverage || {};
    const officialHistory = report.officialHistoryCoverage || {};
    const officialAreas = officialHistory.areas || {};
    const officialAreaRows = Object.values(officialAreas);
    const officialRows = officialAreaRows.reduce((sum, item) => sum + Number(item?.rows || 0), 0);
    const officialAreaDays = officialAreaRows.reduce((sum, item) => sum + Number(item?.daysWithActuals || 0), 0);
    const officialQuarantinedRows = officialAreaRows.reduce((sum, item) => sum + Number(item?.quarantinedRows || 0), 0);
    const overall = report.overallMetrics || {};
    if (statusNode) statusNode.textContent = '解析更新 ' + stampLabel(report.generatedAt);
    const dateRange = coverage.start && coverage.end ? coverage.start.replaceAll('-', '/') + '〜' + coverage.end.replaceAll('-', '/') : '期間未取得';
    summaryNode.textContent =
      '02履歴 ' + number(coverage.dates || 0, 0) + '日（' + dateRange + '） · 9エリア有効30分値 ' +
      number(coverage.validNineAreaIntervals || 0, 0) + '件 · 公式実績アーカイブ ' +
      number(officialRows, 0) + '点／' + number(officialAreaDays, 0) + 'エリア日 · 異常値除外 ' +
      number(officialQuarantinedRows, 0) + '点 · 実績照合 ' +
      number(actual.matchedSamples || 0, 0) + '件／' + number(actual.matchedDays || 0, 0) + '日' +
      (overall.wape == null ? ' · WAPE —（実績照合データ不足）' : ' · 02計画需要のWAPE ' + number(overall.wape, 2) + '%');
    grid.replaceChildren();
    (Array.isArray(report.areaMetrics) ? report.areaMetrics : []).forEach((area) => {
      const card = document.createElement('div');
      card.className = 'df-plan-audit-area';
      const name = document.createElement('strong');
      name.textContent = area.area || 'エリア';
      const value = document.createElement('b');
      value.textContent = area.samples > 0 && area.wape != null ? 'WAPE ' + number(area.wape, 2) + '%' : '照合待ち';
      const detail = document.createElement('small');
      const archived = officialAreas[area.area] || {};
      const quarantineLabel = Number(archived.quarantinedRows || 0) > 0
        ? ' · 異常値除外 ' + number(archived.quarantinedRows, 0) + '点' : '';
      const archiveLabel = Number(archived.rows || 0) > 0
        ? ' · 公式実績 ' + number(archived.daysWithActuals || 0, 0) + '/' +
          number(archived.targetDays || 0, 0) + '日（' + number(archived.coveragePercent || 0, 1) + '%）' + quarantineLabel
        : ' · 公式実績アーカイブ取得待ち' + quarantineLabel;
      detail.textContent = (area.samples > 0
        ? number(area.samples, 0) + '点 · 照合 ' + number(area.matchedDays || 0, 0) + '日 · 平均偏差 ' +
          (Number(area.bias) > 0 ? '+' : '') + number(area.bias, 2) + ' 万kW'
        : '比較可能な実績データなし') + archiveLabel;
      const candidate = report.calibrationCandidates?.[area.area] || {};
      const candidateText = candidate.status === 'promising' ? '補正候補：改善あり' :
        candidate.status === 'no-improvement' ? '補正効果を確認できず' : '補正候補：実績蓄積中';
      const tag = document.createElement('small');
      tag.className = 'df-plan-audit-candidate';
      tag.textContent = candidateText;
      card.append(name, value, detail, tag);
      grid.appendChild(card);
    });
    if (!grid.children.length) {
      const empty = document.createElement('div');
      empty.className = 'df-plan-audit-empty';
      empty.textContent = 'エリア別の照合結果がありません。';
      grid.appendChild(empty);
    }
    if (noteNode) {
      noteNode.textContent =
        '時刻は02の区間終了ラベルを30分戻し、公式実績の区間開始に揃えています。5分実績は同じ30分区間の4点以上を平均し、時刻の補間は行いません。' +
        ' ただし、保存済み02は各予測起点の公表版履歴を網羅していないため、これは事後照合であり、運用時点を再現した予測精度ではありません。補正候補は実績日数と時系列ホールドアウト条件を満たすまで、現在の72時間予測には適用しません。';
    }
  }


  function setCompareEmpty(message) {
    const status = $('dfCompareStatus'), summary = $('dfCompareSummary');
    const areaBody = $('dfCompareAreaRows'), detailBody = $('dfCompareRows');
    const failed = Boolean(state.compareError);
    if (status) status.textContent = failed ? '履歴取得エラー' : '比較データ蓄積中';
    if (summary) summary.textContent = message;
    [areaBody, detailBody].forEach((body) => {
      if (!body) return;
      body.replaceChildren();
      const row = document.createElement('tr'), cell = document.createElement('td');
      cell.colSpan = body === areaBody ? 6 : 8;
      cell.textContent = failed ? '比較履歴を読み込めません。再読み込み後も続く場合は取得エラーを確認してください。' :
        '比較対象となる予測・実績データはまだありません。';
      row.appendChild(cell); body.appendChild(row);
    });
  }

  function renderForecastComparison() {
    const payload = state.comparePayload;
    const areaBody = $('dfCompareAreaRows'), detailBody = $('dfCompareRows');
    const summaryNode = $('dfCompareSummary'), statusNode = $('dfCompareStatus');
    if (!areaBody || !detailBody || !summaryNode) return;
    if (!payload || !Array.isArray(payload.areas)) {
      const archive = state.compareIndex?.archiveStatus || {};
      const snapshots = Number(archive.snapshotCount || 0);
      const archivedAreas = Number(archive.areasWithSnapshots || 0);
      const archiveLine = snapshots > 0
        ? '保存済み予測版 ' + number(snapshots, 0) + '回・' + archivedAreas + '/9エリア' +
          (archive.firstIssuedAt ? ' · 保存開始 ' + stampLabel(archive.firstIssuedAt) : '') +
          (archive.latestIssuedAt ? ' · 最新 ' + stampLabel(archive.latestIssuedAt) : '') + '。'
        : '予測版を保存中です。';
      const waiting = archiveLine + ' 実績が公表されると、同じ時刻の実績と保存済み予測を照合し、約24・48・72時間前の予測別に順次比較日が追加されます。実績欠損は補間せず、カバー率として表示します。';
      setCompareEmpty(state.compareError || waiting);
      if (!state.compareError && $('dfCompareStatus')) {
        $('dfCompareStatus').textContent = snapshots > 0 ? '予測蓄積中 ' + number(snapshots, 0) + '版' : '予測履歴を蓄積中';
      }
      const note = $('dfCompareNote');
      if (note && !state.compareError) {
        note.textContent = waiting + ' 比較対象は導入後に実際に保存した予測版のみです。過去に保存されていない予測値を後から再現することはありません。';
      }
      return;
    }
    const lead = state.compareLead;
    const labels = {'1-24h':'約24時間前', '25-48h':'約48時間前', '49-72h':'約72時間前'};
    const overall = payload.summary?.[lead] || {};
    const fmt = (value, digits = 2, suffix = '') =>
      value == null || !Number.isFinite(Number(value)) ? '—' : number(value, digits) + suffix;
    summaryNode.replaceChildren();
    const line = document.createElement('div');
    line.className = 'df-compare-summary-line';
    line.textContent = labels[lead] + 'に出した予測 · WAPE ' + fmt(overall.wape, 2, '%') +
      ' · MAE ' + fmt(overall.mae, 1, ' 万kW') + ' · 平均偏差 ' +
      (Number(overall.bias) > 0 ? '+' : '') + fmt(overall.bias, 1, ' 万kW') +
      ' · 予測幅内率 ' + fmt(overall.intervalCoveragePercent, 1, '%') +
      ' · 実績カバー ' + fmt(overall.coveragePercent, 1, '%') +
      ' (' + number(overall.samples || 0, 0) + '/' + number(overall.expectedSamples || 216, 0) + '時間)';
    summaryNode.appendChild(line);
    const sub = document.createElement('small');
    sub.textContent = '差分は予測−実績。予測幅内率は保存時の下限〜上限に実績が入った割合、実績カバーは9エリア×24時間に対する照合済み時間の割合です。欠損時間は補間せず、予測幅が保存されていない旧データは幅内率の分母から除外します。';
    summaryNode.appendChild(sub);
    if (statusNode) statusNode.textContent = payload.date + ' · 更新 ' + stampLabel(payload.generatedAt);
    areaBody.replaceChildren();
    payload.areas.forEach((area) => {
      const row = document.createElement('tr');
      if (area.area === state.area) row.className = 'is-selected';
      const metric = area.metrics?.[lead] || {};
      addCell(row, area.area);
      addCell(row, metric.wape == null ? '—' : number(metric.wape, 2) + '%', 'num');
      addCell(row, metric.mae == null ? '—' : number(metric.mae, 1), 'num');
      addCell(row, metric.bias == null ? '—' : (metric.bias > 0 ? '+' : '') + number(metric.bias, 1), 'num');
      addCell(row, metric.intervalCoveragePercent == null ? '—' : number(metric.intervalCoveragePercent, 1) + '%', 'num');
      addCell(row, number(metric.coveragePercent || 0, 1) + '% (' + number(metric.samples || 0, 0) + '/' + number(metric.expectedSamples || 24, 0) + ')', 'num');
      areaBody.appendChild(row);
    });
    const selectedArea = payload.areas.find((item) => item.area === state.area);
    const detailTitle = $('dfCompareDetailTitle');
    if (detailTitle) detailTitle.textContent = (selectedArea?.area || state.area) + ' · ' + labels[lead] + 'の予測';
    detailBody.replaceChildren();
    const rows = Array.isArray(selectedArea?.rows) ? selectedArea.rows : [];
    let matched = 0;
    rows.forEach((item) => {
      const comparison = item[lead];
      if (comparison) matched++;
      const row = document.createElement('tr');
      addCell(row, stampLabel(item.time));
      addCell(row, comparison ? number(comparison.predictedDemand) : '—', 'num');
      addCell(row, number(item.actualDemand), 'num');
      const diff = comparison?.difference;
      const diffClass = diff == null ? 'num' : (diff > 0 ? 'num df-compare-over' : (diff < 0 ? 'num df-compare-under' : 'num'));
      addCell(row, diff == null ? '—' : (diff > 0 ? '+' : '') + number(diff), diffClass);
      addCell(row, comparison ? (comparison.percentageError > 0 ? '+' : '') + number(comparison.percentageError, 2) + '%' : '—', 'num');
      const lower = Number(comparison?.lowerBound), upper = Number(comparison?.upperBound);
      const hasInterval = Number.isFinite(lower) && Number.isFinite(upper);
      const intervalLabel = !hasInterval ? '—' :
        number(lower, 1) + '〜' + number(upper, 1) + ' (' +
        (comparison.intervalStatus === 'inside' ? '範囲内' :
          comparison.intervalStatus === 'below' ? '実績<下限' :
          comparison.intervalStatus === 'above' ? '実績>上限' : '判定なし') + ')';
      const intervalClass = comparison?.intervalStatus === 'inside' ? 'num df-compare-in' :
        (comparison?.intervalStatus === 'below' || comparison?.intervalStatus === 'above') ? 'num df-compare-out' : 'num';
      addCell(row, intervalLabel, intervalClass);
      addCell(row, comparison ? stampLabel(comparison.forecastIssuedAt) : '—');
      addCell(row, comparison ? number(comparison.leadHours, 1) + 'h' : '—', 'num');
      detailBody.appendChild(row);
    });
    if (!rows.length || !matched) {
      const row = document.createElement('tr'), cell = document.createElement('td');
      cell.colSpan = 8;
      cell.textContent = !rows.length ? '選択日の実績がまだ公開されていません。' :
        'このリードタイムの保存済み予測がまだありません。別の日付またはリードタイムを選択してください。';
      row.appendChild(cell); detailBody.appendChild(row);
    }
    const note = $('dfCompareNote');
    if (note) note.textContent = '比較履歴は実際に保存した予測版だけを使用し、同一時刻の公式実績と照合します。予測幅内率は発表済み予測幅の実測カバー率で、目標90%を保証する値ではありません。実績が不足する時間帯はカバー率に反映し、過去に保存されていない予測は再現しません。';
  }

  async function loadComparisonDate(date, force = false) {
    if (!date) { state.comparePayload = null; renderForecastComparison(); return; }
    if (!force && state.comparePayload?.date === date) { renderForecastComparison(); return; }
    try {
      const key = date.replaceAll('-', '');
      const response = await fetch('./demand_forecast_comparison/' + key + '.json', {cache:'no-store'});
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const payload = await response.json();
      if (payload?.schemaVersion !== 1 || payload.date !== date || !Array.isArray(payload.areas))
        throw new Error('比較データの形式が不正です');
      state.comparePayload = payload; state.compareError = '';
    } catch (error) {
      state.comparePayload = null;
      state.compareError = '予測・実績比較を取得できません：' + (error?.message || String(error));
    }
    renderForecastComparison();
  }

  async function loadComparisonIndex() {
    try {
      const response = await fetch('./demand_forecast_comparison/index.json', {cache:'no-store'});
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const payload = await response.json();
      if (payload?.schemaVersion !== 1 || !Array.isArray(payload.dates))
        throw new Error('比較履歴インデックスの形式が不正です');
      state.compareIndex = payload;
      const dates = payload.dates.filter((value) => /^\d{4}-\d{2}-\d{2}$/.test(value));
      const select = $('dfCompareDate');
      if (select) {
        select.replaceChildren();
        dates.forEach((value) => {
          const option = document.createElement('option');
          option.value = value; option.textContent = value.replaceAll('-', '/'); select.appendChild(option);
        });
        if (!dates.includes(state.compareDate)) state.compareDate = dates[0] || '';
        select.value = state.compareDate;
      }
      state.compareError = '';
      if (!state.compareDate) {
        state.comparePayload = null; renderForecastComparison();
        if ($('dfCompareStatus')) $('dfCompareStatus').textContent = '比較データ蓄積中';
        return;
      }
      await loadComparisonDate(state.compareDate, true);
    } catch (error) {
      state.compareIndex = null; state.comparePayload = null;
      state.compareError = '比較履歴を取得できません：' + (error?.message || String(error));
      renderForecastComparison();
    }
  }

  async function loadPlanAudit() {
    try {
      const response = await fetch('./occto_plan_demand_analysis.json', { cache: 'no-store' });
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const report = await response.json();
      if (report?.schemaVersion !== 1 || !Array.isArray(report.areaMetrics)) {
        throw new Error('レポート形式が不正です');
      }
      state.planAudit = report;
      state.planAuditError = '';
    } catch (error) {
      state.planAudit = null;
      state.planAuditError = 'OCCTO 02照合レポートは未生成または取得できません：' + (error?.message || String(error));
    }
    renderPlanAudit();
  }

  async function load(force = false) {
    if (state.loading || (!force && Date.now() - state.lastLoad < 300000)) return;
    state.loading = true;
    try {
      const response = await fetch('./demand_forecast.json', { cache: 'no-store' });
      if (!response.ok) throw new Error('demand_forecast.json HTTP ' + response.status);
      const payload = await response.json();
      if (payload?.schemaVersion !== 1 || !Array.isArray(payload.areas) || !payload.areas.length) {
        throw new Error('予測データの形式が不正です');
      }
      state.payload = payload;
      state.lastLoad = Date.now();
      state.error = '';
      render();
      await loadPlanAudit();
      await loadComparisonIndex();
    } catch (error) {
      state.error = error?.message || String(error);
      showMessage('予測データを取得できません：' + state.error, true);
      const body = $('dfRows');
      if (body) body.innerHTML = '<tr><td colspan="6" class="small">予測データ未公開。次回の自動更新後に再読み込みしてください。</td></tr>';
    } finally {
      state.loading = false;
    }
  }

  function bind() {
    $('dfAreaSelect')?.addEventListener('change', (event) => {
      state.area = event.target.value;
      render();
    });
    $('dfCompareDate')?.addEventListener('change', (event) => {
      state.compareDate = event.target.value;
      loadComparisonDate(state.compareDate, true);
    });
    $('dfCompareLead')?.addEventListener('change', (event) => {
      state.compareLead = event.target.value;
      renderForecastComparison();
    });
    document.querySelectorAll('.df-horizon').forEach((button) => {
      button.addEventListener('click', () => {
        state.hours = Number(button.dataset.hours) || 24;
        render();
      });
    });
    $('mainTabs')?.addEventListener('click', (event) => {
      if (event.target.closest('.tab[data-view="demand-forecast"]')) load(true);
    });
    window.addEventListener('resize', () => {
      if (document.querySelector('.view.active')?.id === 'demand-forecast') render();
    }, { passive: true });
    window.addEventListener('pgm:data-updated', () => {
      if (document.querySelector('.view.active')?.id === 'demand-forecast') load(true);
    });
    window.addEventListener('pgm:weather-updated', () => {
      if (document.querySelector('.view.active')?.id === 'demand-forecast') load(true);
    });
    window.setInterval(() => {
      if (document.querySelector('.view.active')?.id === 'demand-forecast') load(true);
    }, 300000);
  }

  window.PGM_DEMAND_FORECAST_RENDER = () => {
    load().then(render).catch(() => {});
  };
  bind();
})();