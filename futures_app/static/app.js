'use strict';

(() => {
  const $ = (id) => document.getElementById(id);
  const model = { state: null, csrf: null, polling: false, busy: false, period: 1, hover: -1, clockOffset: 0, failures: 0, noticeTimer: null };
  const trialView = { stage: 'test', selected: null, error: '', rendered: null, confirmation: null };
  const regimeView = { stage: 'test', selected: 'switch', error: '', rendered: null };
  const dualView = { book: 'main', record: 'fills', closing: null, history: null };
  const actionLabels = { hold: '继续观察', wait: '继续观察', observe: '继续观察', open_long: '开仓做多', open_short: '开仓做空', close: '平仓', close_long: '平多仓', close_short: '平空仓', tighten_stop: '收紧止损', update_stop: '调整止损' };
  const statusLabels = { filled: '已成交', executed: '已执行', not_executed: '仅分析', rejected: '已拒绝', pending: '等待成交', cancelled: '已撤销', canceled: '已撤销', blocked: '已阻止', accepted: '已接受', completed: '已完成', failed: '失败', waiting: '等待验证', pending_validation: '等待验证', pending_validation_samples: '验证样本不足', historical_rejected: '留出验证未通过', contract_changed: '合约变化已停止', superseded: '已被新版替代', insufficient_data: '样本不足', shadow: '影子模拟', shadow_testing: '影子模拟', promoted: '已启用', active: '使用中', rolled_back: '已回退', passed: '验证通过', evaluated: '已评估', draft: '候选方案' };
  const riskLabels = { low: '较低', medium: '中等', moderate: '中等', high: '较高', critical: '高风险', unknown: '未知' };
  const numberFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2, minimumFractionDigits: 2 });
  const priceFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1, minimumFractionDigits: 1 });
  const compactFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 1, notation: 'compact' });
  const timeFormat = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
  const minuteFormat = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false, hour: '2-digit', minute: '2-digit' });
  const fullFormat = new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });

  const first = (...values) => values.find((value) => value !== undefined && value !== null && value !== '');
  const num = (value) => value !== null && value !== undefined && value !== '' && Number.isFinite(Number(value)) ? Number(value) : null;
  const money = (value) => num(value) === null ? '—' : numberFormat.format(Number(value));
  const price = (value) => num(value) === null ? '—' : priceFormat.format(Number(value));
  const count = (value) => num(value) === null ? '—' : new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 0 }).format(Number(value));
  const compact = (value) => num(value) === null ? '—' : compactFormat.format(Number(value));
  const array = (value) => Array.isArray(value) ? value : [];
  const activeTrial = () => array(model.state?.trials?.rows).find((row) => row.id === model.state.trials.active);
  const text = (id, value) => { const element = $(id); if (element) element.textContent = value === null || value === undefined || value === '' ? '—' : String(value); };
  const classed = (element, name, enabled) => { if (element) element.classList.toggle(name, Boolean(enabled)); };
  const pnl = (id, value, signed = false) => {
    const element = $(id); const valueNum = num(value);
    text(id, valueNum === null ? '—' : (signed && valueNum > 0 ? '+' : '') + money(valueNum));
    classed(element, 'positive', valueNum !== null && valueNum > 0);
    classed(element, 'negative', valueNum !== null && valueNum < 0);
  };
  const el = (tag, className, value) => {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (value !== undefined && value !== null) element.textContent = String(value);
    return element;
  };

  function dateOf(value) {
    if (value === null || value === undefined || value === '') return null;
    let input = value;
    if (typeof value === 'number') input = value > 1e16 ? value / 1e6 : value > 1e11 ? value : value * 1000;
    if (typeof input === 'string' && /^\d{4}-\d\d-\d\d \d\d:/.test(input)) input = input.replace(' ', 'T') + (/[zZ]|[+-]\d\d:\d\d$/.test(input) ? '' : '+08:00');
    if (typeof input === 'string' && /^\d{4}-\d\d-\d\dT\d\d:/.test(input) && !/[zZ]|[+-]\d\d:\d\d$/.test(input)) input += '+08:00';
    const result = new Date(input);
    return Number.isNaN(result.getTime()) ? null : result;
  }
  const time = (value, full = false) => { const date = dateOf(value); return date ? (full ? fullFormat : timeFormat).format(date) : '—'; };
  const isoTime = (item) => first(item?.timestamp, item?.created_at, item?.time, item?.datetime, item?.checked_at, item?.received_at);

  function plain(value) {
    if (typeof value === 'string') return value;
    if (typeof value === 'number' || typeof value === 'boolean') return String(value);
    if (Array.isArray(value)) return value.map(plain).filter(Boolean).join('；');
    if (value && typeof value === 'object') {
      const chosen = first(value.summary, value.reason, value.assessment, value.message, value.description, value.text, value.rationale);
      if (chosen !== undefined) return plain(chosen);
      return Object.entries(value).filter(([key]) => !['risk_level', 'action', 'strategy_version', 'status'].includes(key)).map(([, item]) => plain(item)).filter(Boolean).join('；');
    }
    return '';
  }

  function readableAI(value) {
    return plain(value).replace(/\beligible_actions\b/g, '允许的交易动作').replace(/\bexecution_allowed\b/g, '当前成交条件').replace(/\bopen_long\b/g, '开仓做多').replace(/\bopen_short\b/g, '开仓做空').replace(/\bhold\b/g, '观望').replace(/\bobserve\b/g, '观望').replace(/\bunknown\b/g, '未知').replace(/\bfalse\b/g, '不满足').replace(/\btrue\b/g, '满足');
  }

  function unpack(value) {
    if (!value || typeof value !== 'object') return value || {};
    let parsed = {};
    for (const key of ['data', 'payload', 'decision', 'result', 'content']) {
      const raw = value[key];
      if (raw && typeof raw === 'object' && !Array.isArray(raw)) parsed = { ...parsed, ...raw };
      if (typeof raw === 'string' && raw.trim().startsWith('{')) {
        try { const candidate = JSON.parse(raw); if (candidate && typeof candidate === 'object' && !Array.isArray(candidate)) parsed = { ...parsed, ...candidate }; } catch (_) { /* A display record may contain plain text. */ }
      }
    }
    return { ...value, ...parsed };
  }

  function notify(message, type = '', persistent = false) {
    clearTimeout(model.noticeTimer);
    const notice = $('notice');
    notice.textContent = message;
    notice.className = 'notice' + (type ? ' ' + type : '');
    notice.hidden = !message;
    if (!persistent && message) model.noticeTimer = setTimeout(() => { notice.hidden = true; }, 9000);
  }

  async function fetchJSON(url, options = {}, timeout = 10000) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeout);
    try {
      const response = await fetch(url, { credentials: 'same-origin', cache: 'no-store', ...options, signal: controller.signal });
      const contentType = response.headers.get('content-type') || '';
      const result = contentType.includes('application/json') ? await response.json() : {};
      if (!response.ok || result.ok === false) {
        const failure = new Error(plain(first(result.message, result.error, result.reason)) || `服务返回 ${response.status}`);
        failure.status = response.status;
        throw failure;
      }
      return result;
    } finally { clearTimeout(timer); }
  }

  async function bootstrap() {
    const result = await fetchJSON('/api/bootstrap');
    model.csrf = result.csrf_token;
    if (!model.csrf) throw new Error('本地服务校验尚未就绪，请稍后重试。');
  }

  async function poll() {
    if (model.polling) return;
    model.polling = true;
    try {
      const state = await fetchJSON('/api/state');
      const firstLoad = !model.state;
      model.state = state;
      const serverDate = dateOf(state.server_time);
      if (serverDate) model.clockOffset = serverDate.getTime() - Date.now();
      model.failures = 0;
      $('connection-status').className = 'connection connected';
      $('connection-status').lastElementChild.textContent = '本地服务已连接';
      render(state);
      const anchor = location.hash.slice(1);
      if (firstLoad && ['dual', 'trials', 'regimes'].includes(anchor) && state[anchor]) {
        document.querySelectorAll('.nav-link').forEach((link) => classed(link, 'active', link.id === anchor + '-link'));
        $(anchor).scrollIntoView();
      }
    } catch (error) {
      model.failures += 1;
      $('connection-status').className = 'connection disconnected';
      $('connection-status').lastElementChild.textContent = '正在重连';
      text('runtime-label', '本地服务连接中断');
      text('runtime-description', '正在自动重试；页面保留最后一次数据，请留意行情时效。');
      classed($('runtime-dot'), 'error', true);
      classed($('runtime-dot'), 'live', false);
      text('footer-status', '服务未连接 · 显示最后一次收到的数据');
      updateControls();
      if (model.failures === 1) notify('暂时无法连接本地服务，正在自动重试。', 'error', true);
    } finally {
      model.polling = false;
      setTimeout(poll, 2000);
    }
  }

  async function control(action, change) {
    if (model.busy) return;
    const theoryAction = action.startsWith('theory_');
    const researchView = action === 'regime_backtest' ? regimeView : ['backtest', 'adopt', 'restore'].includes(action) ? trialView : null;
    if (researchView) researchView.error = '';
    trialView.confirmation = null;
    model.busy = true;
    updateControls();
    if (action === 'close') $('close-confirm').hidden = true;
    const messages = { start: '正在启动自动模拟…', pause: '正在暂停新开仓…', close: '正在提交模拟平仓…', analyze: model.state?.ai?.daily_rules ? '正在请求生成今日规则…' : '正在请求AI分析…', review: '正在生成交易复盘…', check: '正在读取连接与配置状态…' };
    if (theoryAction) theoryResult('正在处理理论盘请求…');
    else notify(messages[action] || '正在处理…');
    try {
      if (!model.csrf) await bootstrap();
      const payload = action === 'theory_close' ? { action, position_id: change.position_id }
        : change ? { action, id: change.id, token: change.token } : { action };
      const requestOptions = {
        method: 'POST', headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': model.csrf }, body: JSON.stringify(payload),
      };
      let result;
      try { result = await fetchJSON('/api/control', requestOptions, action === 'check' ? 100000 : 45000); }
      catch (error) {
        // A rejected CSRF request has not reached control(); restart recovery is safe.
        if (error.status !== 403) throw error;
        await bootstrap();
        requestOptions.headers['X-CSRF-Token'] = model.csrf;
        result = await fetchJSON('/api/control', requestOptions, action === 'check' ? 100000 : 45000);
      }
      const defaults = { start: '自动模拟已启动，开仓仍需满足策略与风控条件。', pause: '已暂停新开仓，持仓风控继续运行。', close: '模拟平仓请求已处理，请查看成交与运行记录。', analyze: '分析请求已提交。', review: '复盘请求已提交。', check: '状态检查已完成。' };
      const resultStatus = first(result.status, result.result?.status);
      const isBlocked = ['failed', 'blocked', 'rejected', 'busy'].includes(resultStatus);
      let message = plain(first(result.message, result.reason, result.result?.message, result.result?.reason)) || defaults[action];
      if (researchView) {
        message ||= isBlocked ? '操作未完成，请检查当前模拟盘状态。' : change ? '模拟盘规则已切换。' : '回测任务已提交。';
        if (isBlocked) researchView.error = message;
      }
      if (action === 'check' && typeof result.model_key_configured === 'boolean') message += result.model_key_configured ? ' 模型密钥已配置。' : ' 模型密钥尚未配置。';
      if (theoryAction) theoryResult(message || (isBlocked ? '理论盘操作未完成' : '理论盘请求已处理'), isBlocked);
      else notify(message, isBlocked ? 'error' : 'success');
      const state = await fetchJSON('/api/state');
      model.state = state; render(state);
    } catch (error) {
      const message = error.name === 'AbortError' ? '请求仍未返回。请查看运行记录，确认处理状态后再操作。' : error.message || '请求失败，请稍后重试。';
      if (researchView) {
        researchView.error = message;
        if (researchView === regimeView) renderRegimes(model.state?.regimes);
        else renderTrials(model.state?.trials);
      }
      if (theoryAction) theoryResult(message, true);
      else notify(message, 'error', true);
    } finally { model.busy = false; updateControls(); }
  }

  function updateControls() {
    const ready = Boolean(model.state) && model.failures === 0;
    const runtime = model.state?.runtime || {};
    const running = Boolean(first(runtime.running, runtime.auto_trading_enabled, false));
    $('start-button').disabled = !ready || model.busy || running;
    $('pause-button').disabled = !ready || model.busy || !running;
    $('check-button').disabled = model.busy;
    const daily = model.state?.ai?.daily_rules;
    $('analyze-button').disabled = !ready || model.busy || runtime.model_busy === true || daily?.status === 'ready' || (daily && !model.state?.calendar?.is_trading_day) || ['analyzing', 'running'].includes(model.state?.ai?.status);
    text('analyze-button', daily ? ({ ready: '今日规则已生成', generating: '生成中…', fallback: '重试生成' }[daily.status] || '生成今日规则') : '立即分析');
    $('review-button').disabled = !ready || model.busy || runtime.model_busy === true || model.state?.ai?.review_running === true;
    for (const [button, group] of [['backtest-button', model.state?.trials], ['regime-backtest', model.state?.regimes]]) {
      $(button).disabled = !ready || model.busy || !group?.enabled || group.busy;
      text(button, group?.busy ? '回测中…' : group?.as_of ? '重新回测' : '开始回测');
    }
    updateTrialControls();
    updateTheoryControls(ready && !model.busy);
    $('close-button').disabled = !ready || model.busy || !model.state?.position;
    $('confirm-close').disabled = $('close-button').disabled;
    const dual = model.state?.dual;
    text('start-button', dual ? (running ? '主盘运行中' : '▶ 启动主盘') : (running ? '自动模拟运行中' : '▶ 启动自动模拟'));
    text('pause-button', dual ? 'Ⅱ 暂停主盘开仓' : 'Ⅱ 暂停开仓');
    text('close-button', dual ? '主盘平仓' : '平仓');
    text('confirm-close', dual ? '确认主盘平仓' : '确认模拟平仓');
  }

  function render(state) {
    const account = state.account || {};
    const runtime = state.runtime || {};
    const market = state.market || {};
    const quote = market.quote || {};
    const calendar = state.calendar || {};
    const running = Boolean(first(runtime.running, runtime.auto_trading_enabled, false));
    const open = Boolean(first(calendar.session_open, market.session?.open, market.session?.is_open, false));
    text('runtime-label', (state.dual ? '主盘' : '自动模拟') + (running ? '运行中' : '已暂停'));
    text('runtime-description', running ? (open ? '按策略评估交易机会，独立风控持续检查持仓' : '当前休市，保留持仓并等待下一交易时段') : '暂停新开仓，已有持仓仍接受程序风控检查');
    if (account.entry_blocked) text('runtime-description', plain(first(account.entry_block_reason, account.block_reason)) || '风控限制已触发，暂停新开仓');
    else if (running && activeTrial()) text('runtime-description', '当前使用固定 v2 与「' + activeTrial().name + '」，每日调参仅供参考。');
    else if (running && state.ai?.daily_rules && !state.ai.daily_rules.active) text('runtime-description', '今日规则准备中，持仓保护持续运行');
    classed($('runtime-dot'), 'live', running && !account.entry_blocked);
    classed($('runtime-dot'), 'warning', !running || Boolean(account.entry_blocked));
    classed($('runtime-dot'), 'error', Boolean(runtime.last_error));
    text('session-label', first(calendar.session_label, calendar.session, market.session?.label, typeof market.session === 'string' ? market.session : null, open ? '交易时段' : '休市'));
    if (runtime.last_error) notify(plain(runtime.last_error), 'error', true);
    pnl('metric-equity', first(account.equity, account.balance, account.net_equity));
    $('metric-equity').classList.remove('positive', 'negative');
    text('metric-initial', money(first(account.initial_balance, account.initial_balance_cny)));
    pnl('metric-daily', first(account.daily_pnl, account.day_pnl), true);
    text('metric-daily-limit', num(first(account.daily_loss_limit, account.daily_loss_stop_new_entries_cny)) === null ? '—' : '−' + money(first(account.daily_loss_limit, account.daily_loss_stop_new_entries_cny)));
    text('metric-margin', money(first(account.margin, account.margin_used)));
    pnl('metric-unrealized', first(account.unrealized_pnl, account.floating_pnl), true);
    text('metric-available', money(first(account.available, account.available_funds)));
    text('metric-fees', money(first(account.total_fees, account.fees_paid, account.fees)));
    text('contract-symbol', first(market.symbol, quote.symbol, quote.instrument_id, '等待合约'));
    text('last-price', price(quote.last_price));
    const previousClose = num(first(quote.pre_close, quote.pre_settlement, quote.previous_close));
    const latest = num(quote.last_price);
    if (previousClose !== null && latest !== null) {
      const change = latest - previousClose;
      text('price-change', (change > 0 ? '+' : '') + price(change) + '  /  ' + (change > 0 ? '+' : '') + (change / previousClose * 100).toFixed(2) + '%');
      classed($('last-price'), 'positive', change > 0); classed($('last-price'), 'negative', change < 0);
      classed($('price-change'), 'positive', change > 0); classed($('price-change'), 'negative', change < 0);
    } else {
      text('price-change', latest !== null ? '实际月份合约行情' : '等待行情快照');
      $('last-price').classList.remove('positive', 'negative'); $('price-change').classList.remove('positive', 'negative');
    }
    text('bid-price', price(quote.bid_price1)); text('ask-price', price(quote.ask_price1));
    text('quote-volume', compact(quote.volume)); text('open-interest', compact(quote.open_interest));
    const feedStatus = String(market.status || 'waiting');
    const feedLive = ['live', 'connected', 'ready', 'streaming'].includes(feedStatus);
    const feedError = ['failed', 'error', 'disconnected'].includes(feedStatus);
    const feedName = feedLive ? (open ? '行情已连接' : '已连接 · 休市') : feedError ? '行情连接异常' : ({ starting: '行情连接中', connecting: '行情连接中', snapshot: '行情快照', stale: '行情已过时', closed: '休市快照', waiting: '等待行情' }[feedStatus] || '等待行情');
    $('feed-badge').className = 'badge ' + (feedError ? 'badge-red' : feedLive && open ? 'badge-green' : 'badge-neutral');
    text('feed-badge', feedName);
    if (market.error) $('feed-badge').title = plain(market.error);
    text('quote-timestamp', quote.datetime ? '行情时间 ' + time(quote.datetime) : '尚未收到行情');
    renderDual(state, running);
    renderAI(state.ai || {}, calendar, runtime);
    renderPosition(state.position, account);
    renderTables(state);
    renderTrials(state.trials);
    renderRegimes(state.regimes);
    renderStrategy(state.strategy || {});
    renderReviews(state.reviews);
    renderAssumptions(state.cost_assumptions || {}, account, state.risk_limits || {});
    renderEvents(state.events);
    text('last-sync', '已同步 ' + time(state.server_time));
    text('footer-status', '账户数据保存在本机 · 最近同步 ' + time(state.server_time));
    updateControls(); updateClock(); drawChart(); drawSparkline();
  }

  function renderAI(ai, calendar, runtime) {
    text('ai-title', ai.daily_rules ? '今日规则' : '信号审核');
    text('decision-caption', ai.daily_rules ? '当日市场判断' : '最近一次判断');
    text('risk-caption', ai.daily_rules ? '当前执行参数' : '持仓风险评估');
    if (ai.daily_rules) {
      renderDailyAI(ai, calendar);
    } else {
      const latestDecisions = array(ai.decisions).filter((record) => unpack(record).action);
      const lastRaw = ai.last_decision && unpack(ai.last_decision).action ? ai.last_decision : latestDecisions[0];
      const last = lastRaw ? unpack(lastRaw) : null;
      const statusMap = { analyzing: '分析中', running: '分析中', ready: '就绪', idle: '等待下一次', paused: '已暂停', error: '调用异常', failed: '调用异常', budget_exhausted: '今日预算已满', budget_blocked: '预算受限', waiting: '等待分析', waiting_market: '等待行情', market_closed: '休市等待' };
      const status = ai.status || (last ? 'idle' : 'waiting');
      text('ai-status', statusMap[status] || status);
      $('ai-status').className = 'badge ' + (['error', 'failed'].includes(status) || /失败|异常/.test(status) ? 'badge-red' : ['budget_exhausted', 'budget_blocked'].includes(status) || /预算/.test(status) ? 'badge-amber' : runtime.model_busy || ['analyzing', 'running'].includes(status) ? 'badge-blue loading-pulse' : 'badge-neutral');
      text('decision-action', last ? actionLabels[last.action] || plain(last.action) || '继续观察' : '等待分析');
      const action = last?.action || '';
      classed($('decision-action'), 'positive', action === 'open_long'); classed($('decision-action'), 'negative', action === 'open_short');
      const matchingRecord = last?.request_id ? latestDecisions.find((record) => record.request_id === last.request_id) : latestDecisions[0];
      text('decision-time', last ? time(first(isoTime(last), isoTime(matchingRecord))) : '—');
      text('decision-reason', last ? readableAI(first(last.reason, last.rationale, last.message)) || '本次未提供判断理由。' : '启动自动模拟后，AI 将结合行情、持仓与风险信息作出判断。');
      const execution = last?.execution;
      const executionElement = $('decision-execution');
      executionElement.hidden = !execution;
      executionElement.replaceChildren();
      if (execution) {
        executionElement.append(el('span', 'badge ' + (execution.status === 'executed' || execution.status === 'filled' ? 'badge-green' : execution.status === 'blocked' || execution.status === 'rejected' ? 'badge-amber' : 'badge-neutral'), statusLabels[execution.status] || '仅分析'));
        if (execution.reason) executionElement.append(el('span', '', plain(execution.reason)));
      }
      const risk = String(first(last?.risk_level, last?.risk?.level, 'unknown')).toLowerCase();
      text('risk-level', last ? riskLabels[risk] || '未知' : '待评估');
      $('risk-level').className = 'risk-tag ' + (['low', 'medium', 'high'].includes(risk) ? risk : risk === 'moderate' ? 'medium' : risk === 'critical' ? 'high' : '');
      text('closure-assessment', last ? readableAI(first(last.closure_assessment, last.overnight_risk, last.risk?.closure_assessment)) || '本次未提供休市风险结论，相关风险信息仍需留意。' : '允许隔夜、跨周末和长假持仓，休市风险纳入 AI 判断。');
      const riskDetails = $('risk-details'); riskDetails.replaceChildren();
      if (num(calendar.closure_hours) !== null && calendar.closure_hours > 0) riskDetails.append(el('span', '', '预计休市 ' + Number(calendar.closure_hours).toFixed(1) + ' 小时'));
      if (calendar.is_weekend_or_holiday) riskDetails.append(el('span', '', '周末 / 长假风险'));
      if (calendar.known_events_status === 'unknown' || calendar.known_events_status === 'unavailable') riskDetails.append(el('span', '', '事件信息未知'));
      if (calendar.calendar_verified === false || calendar.exchange_calendar_verified === false) riskDetails.append(el('span', '', '交易日历待核验'));
    }
    const usage = ai.usage || {};
    const spent = num(first(usage.spent_usd, usage.cost_usd, usage.actual_cost_usd, usage.total_cost_usd, usage.used_usd));
    const reserved = num(first(usage.reserved_or_uncertain_usd, usage.reserved_usd, usage.reserved_cost_usd, 0));
    const accounted = num(first(usage.accounted_usd, spent === null ? null : spent + (reserved || 0)));
    const budget = num(first(usage.daily_budget_usd, usage.budget_usd, usage.limit_usd));
    text('model-cost', (accounted === null ? '—' : '$' + accounted.toFixed(4)) + ' / ' + (budget === null ? '—' : '$' + budget.toFixed(2)));
    $('model-cost').title = reserved > 0 ? '包含已预留或费用待确认的额度，平台账单为准。' : '按配置的模型标准价格计账，平台账单为准。';
    $('budget-progress').style.width = accounted !== null && budget > 0 ? Math.min(100, accounted / budget * 100) + '%' : '0%';
    const tokens = num(first(usage.total_tokens, (num(usage.input_tokens) !== null && num(usage.output_tokens) !== null) ? Number(usage.input_tokens) + Number(usage.output_tokens) : null));
    const requests = num(first(usage.requests, usage.request_count, usage.calls));
    text('model-token-count', (tokens === null ? '暂无调用用量' : count(tokens) + ' token' + (requests === null ? '' : ' · ' + count(requests) + ' 次调用')) + (reserved > 0 ? ' · 含预留' : ''));
    text('model-name', first(ai.model_name, ai.model, usage.model));
  }

  function renderDailyAI(ai, calendar) {
    const daily = ai.daily_rules;
    const names = { ready: '已生成', generating: '生成中', fallback: '基础规则运行', waiting: '等待生成' };
    const regimes = { normal: '常态市场', risk_off: '风险偏好下降', volatile: '波动上升', mixed: '市场信号分化' };
    text('ai-status', names[daily.status] || '等待生成');
    $('ai-status').className = 'badge ' + ({ ready: 'badge-green', generating: 'badge-blue loading-pulse', fallback: 'badge-amber' }[daily.status] || 'badge-neutral');
    text('decision-action', daily.status === 'ready' ? regimes[daily.regime] || '已生成' : names[daily.status]);
    $('decision-action').classList.remove('positive', 'negative');
    text('decision-time', time(daily.generated_at, true));
    text('decision-reason', daily.summary || daily.message);
    const execution = $('decision-execution');
    const last = ai.last_decision;
    execution.hidden = last?.origin !== 'rules';
    execution.replaceChildren();
    if (last?.origin === 'rules') {
      execution.append(el('span', 'badge badge-neutral', '最近规则执行'), el('span', '',
        time(last.created_at, true) + ' · ' + (actionLabels[last.action] || last.action) + ' · ' + (last.execution?.reason || last.reason)));
    }
    text('risk-level', daily.base.version);
    $('risk-level').className = 'risk-tag';
    const plan = activeTrial();
    const policy = plan ? model.state.strategy?.current?.execution || daily.strategy.execution : daily.strategy.execution;
    if (plan) {
      text('ai-title', '模拟盘规则');
      text('ai-status', '固定规则');
      $('ai-status').className = 'badge badge-blue';
      text('decision-caption', '当前验证方案');
      text('decision-action', plan.name);
      text('decision-time', '固定 v2');
      text('decision-reason', plan.description);
    }
    text('closure-assessment', '净盈亏比至少 ' + policy.minimum_net_reward_risk + '，亏损后冷却 ' + policy.loss_cooldown_minutes + ' 分钟。' +
      (plan ? '每日调参仅供参考，不参与模拟成交。' : '信号与止损止盈由程序统一执行。'));
    const details = $('risk-details'); details.replaceChildren();
    details.append(el('span', '', daily.trading_day), el('span', '', '已尝试 ' + daily.attempts + ' 次'));
    if (daily.error_code) details.append(el('span', '', '生成异常 · ' + daily.error_code));
    if (!calendar.calendar_verified) details.append(el('span', '', '交易日历待核验'));
  }

  function renderPosition(position, account) {
    const container = $('position-content'); container.replaceChildren();
    const quantity = position ? first(position.quantity, position.volume, position.lots, 1) : 0;
    text('position-count', count(quantity) + ' / ' + count(first(model.state?.risk_limits?.max_position_contracts, account.max_position_contracts, 1)) + ' 手');
    if (!position) {
      const empty = el('div', 'empty-inline'); empty.append(el('span', 'empty-icon', '◇'));
      const copy = el('div'); copy.append(el('strong', '', '当前空仓'), el('p', '', '等待满足策略与风控条件的交易机会'));
      empty.append(copy); container.append(empty); $('close-confirm').hidden = true; return;
    }
    const grid = el('div', 'position-grid');
    const contract = el('div'); const heading = el('div', 'position-contract', first(position.symbol, position.contract, position.instrument_id, '—'));
    const direction = String(first(position.direction, position.side, position.action, '')).toLowerCase();
    const long = ['long', 'buy', 'open_long', '1'].includes(direction);
    heading.append(el('span', 'position-direction ' + (long ? 'positive' : 'negative'), long ? '多头 ' + count(quantity) + '手' : '空头 ' + count(quantity) + '手'));
    contract.append(heading, el('div', 'position-meta', '开仓 ' + time(first(position.opened_at, position.entry_time, position.open_time), true)));
    grid.append(contract);
    const field = (label, value, className = '') => { const item = el('div', 'position-field'); item.append(el('span', '', label), el('strong', className, value)); grid.append(item); };
    field('开仓均价', price(first(position.entry_price, position.open_price, position.average_price)));
    field('止损 / 止盈', price(first(position.stop_loss, position.stop_price)) + ' / ' + price(first(position.take_profit, position.target_price)));
    const unrealized = num(first(position.unrealized_pnl, account.unrealized_pnl));
    field('浮动盈亏', (unrealized > 0 ? '+' : '') + money(unrealized), unrealized > 0 ? 'positive' : unrealized < 0 ? 'negative' : '');
    field('持仓策略版本', first(position.strategy_version, position.version, '—'));
    container.append(grid);
    const reason = plain(first(position.entry_reason, position.reason));
    if (reason) container.append(el('p', 'position-meta', '开仓理由：' + reason));
  }

  function emptyTable(body, columns, message) {
    body.replaceChildren(); const row = el('tr'); const cell = el('td', 'empty-cell', message); cell.colSpan = columns; row.append(cell); body.append(row);
  }
  function cell(value, className = '', secondary = null) {
    const element = el('td', className, value);
    if (secondary !== null && secondary !== undefined && secondary !== '') element.append(el('span', 'table-secondary', secondary));
    return element;
  }

  function renderTables(state) {
    const trades = array(first(state.trades, state.history?.trades));
    const orders = array(first(state.orders, state.history?.orders));
    const decisions = array(first(state.ai?.decisions, state.decisions)).filter((record) => unpack(record).action);
    text('trades-count', trades.length); text('orders-count', orders.length); text('decisions-count', decisions.length);
    const tradeBody = $('trades-body'); tradeBody.replaceChildren();
    if (!trades.length) emptyTable(tradeBody, 6, '暂无成交记录 · 模拟成交后会显示价格与费用明细');
    for (const raw of trades.slice(0, 70)) {
      const trade = unpack(raw); const row = el('tr');
      const direction = first(trade.action, trade.direction, trade.side, '');
      const closed = String(trade.action || '').startsWith('close');
      const net = closed ? num(first(trade.net_pnl, trade.net_profit, trade.pnl, trade.realized_pnl)) : null;
      row.append(cell(time(isoTime(trade), true)), cell(first(trade.symbol, trade.contract, '—'), '', actionLabels[direction] || ({ buy: '买入', sell: '卖出', long: '多仓', short: '空仓', open: '开仓', close_today: '平今', close_previous: '平历史仓' }[direction] || direction)), cell(price(first(trade.price, trade.fill_price, trade.exit_price)) + ' / ' + count(first(trade.quantity, trade.volume, trade.lots, 1)) + '手', 'number'));
      const cost = first(trade.total_fees, trade.fees?.total, num(trade.fees), trade.fee, trade.commission);
      const feeParts = [];
      if (num(trade.fees?.exchange_fee_assumption) !== null) feeParts.push('手续费 ' + money(trade.fees.exchange_fee_assumption));
      if (num(trade.fees?.broker_commission_assumption) !== null) feeParts.push('佣金 ' + money(trade.fees.broker_commission_assumption));
      if (num(trade.slippage_cost) !== null) feeParts.push('滑点影响 ' + money(trade.slippage_cost));
      row.append(cell(money(cost), 'number', feeParts.join(' / ') || null));
      row.append(cell(net === null ? '—' : (net > 0 ? '+' : '') + money(net), 'number ' + (net > 0 ? 'positive' : net < 0 ? 'negative' : ''), closed ? '含开平仓费用' : '开仓费用已计入账户'));
      row.append(cell(first(trade.strategy_version, '—'), '', first(trade.assumption_version, trade.cost_version, trade.cost_assumption_version, '成本假设版本待记录')));
      row.title = plain(first(trade.reason, trade.exit_reason, trade.entry_reason)); tradeBody.append(row);
    }
    const orderBody = $('orders-body'); orderBody.replaceChildren();
    if (!orders.length) emptyTable(orderBody, 5, '暂无委托记录');
    for (const raw of orders.slice(0, 70)) {
      const order = unpack(raw); const row = el('tr'); const status = order.status || '';
      row.append(cell(time(isoTime(order), true)), cell(first(order.symbol, order.contract, '—'), '', actionLabels[order.action] || order.action || '—'));
      const statusCell = cell(''); statusCell.append(el('span', 'badge ' + (['rejected', 'failed', 'blocked'].includes(status) ? 'badge-amber' : status === 'filled' ? 'badge-green' : 'badge-neutral'), statusLabels[status] || status || '—')); row.append(statusCell);
      row.append(cell(price(first(order.fill_price, order.price, order.limit_price)) + ' / ' + count(first(order.quantity, order.volume, 1)) + '手', 'number'), cell(plain(first(order.reason, order.message, order.reject_reason)) || '—', 'table-reason'));
      orderBody.append(row);
    }
    const decisionBody = $('decisions-body'); decisionBody.replaceChildren();
    if (!decisions.length) emptyTable(decisionBody, 5, '暂无AI决策记录');
    for (const raw of decisions.slice(0, 70)) {
      const decision = unpack(raw); const row = el('tr');
      row.append(cell(time(isoTime(decision), true)), cell(actionLabels[decision.action] || decision.action || '—'), cell(riskLabels[decision.risk_level] || '未知'), cell(readableAI(first(decision.reason, decision.message)) || '—', 'table-reason'), cell(first(decision.strategy_version, '—'))); decisionBody.append(row);
    }
  }

  const trialStatuses = {
    base: ['对照', 'blue'], pending: ['待验证', 'neutral'], pass: ['通过', 'green'], fail: ['未通过', 'amber'],
    reference: ['日线参考', 'neutral'],
  };
  const trialBadge = (status) => {
    const [label, style] = trialStatuses[status] || trialStatuses.pending;
    return el('span', 'badge badge-' + style, label);
  };
  const signedMoney = (amount) => (num(amount) > 0 ? '+' : '') + money(amount);
  const amountCell = (n, format = signedMoney) => cell(format(n), 'number' + (n > 0 ? ' positive' : n < 0 ? ' negative' : ''));
  function profitFactor(stats) {
    const factor = num(stats.profit_factor);
    if (factor === null) return stats.wins > 0 && stats.losses === 0 ? '无亏损' : '—';
    return factor < 1.2 && factor.toFixed(4) === '1.2000' ? '<1.2000' : factor.toFixed(4);
  }

  function renderStudyStatus(prefix, study, error) {
    const message = plain(error || study.message);
    const stamp = study.source?.fixed === false ? '缓存预览 ' : '已回测 ';
    text(prefix + '-status', !study.enabled ? '已关闭' : study.busy ? '回测中' : error ? '验证异常' : study.as_of ? stamp + time(study.as_of, true) : '等待行情');
    $(prefix + '-status').className = 'badge ' + (error ? 'badge-amber' : study.busy ? 'badge-blue loading-pulse' : 'badge-neutral');
    $(prefix + '-message').hidden = !message;
    classed($(prefix + '-message'), 'warning', error);
    text(prefix + '-message', message);
    $(prefix + '-report').hidden = !array(study.rows).length;
  }

  function studyPeriod(study, stage, baseline) {
    if (stage === 'forward') {
      return (study.started_at ? '开始于 ' + time(study.started_at, true) : '等待实时行情') + ' · 有效交易日 ' + count(baseline?.days) +
        ' 天 · 今天已观察 ' + count(study.today_minutes) + ' 分钟，满 216 分钟计 1 天';
    }
    const span = stage === 'history' ? study.source : study.source?.split?.[stage];
    const captions = { test: '最后 20%', train: '前 60%', validation: '中间 20%', history: '含研究段和选参段' };
    return captions[stage] + (span?.start && span?.end ? ' · ' + span.start + ' 至 ' + span.end + (span.days ? ' · ' + count(span.days) + ' 个交易日' : '') : ' · 等待回测结果');
  }

  // Only replace result cells. A poll must not move focus off the selected rule.
  function studyRow(body, index, row, { selected, detail, key, active }) {
    const tr = body.rows[index] || body.insertRow();
    if (!tr.cells.length) {
      const button = el('button', 'trial-select');
      button.setAttribute('aria-controls', detail);
      tr.insertCell().append(button);
    }
    const button = tr.cells[0].firstElementChild;
    button.textContent = row.name + (row.id === active ? ' · 使用中' : '');
    button.dataset[key] = row.id;
    button.setAttribute('aria-pressed', String(row === selected));
    classed(tr, 'active', row === selected);
    while (tr.cells.length > 1) tr.deleteCell(-1);
    return tr;
  }

  function updateTrialControls() {
    const trials = model.state?.trials;
    const row = array(trials?.rows).find((r) => r.id === trialView.selected);
    const restore = row && row.id === trials.active;
    const action = restore ? 'restore' : 'adopt';
    const eligible = row && row.id !== 'base' && (restore || row.status === 'pass');
    const blocked = !eligible || !trials.token || model.failures || model.busy || model.state.position || trials.busy ||
      (!restore && (!trials.enabled || trials.active || trials.error));
    const pending = trialView.confirmation;
    // Any change to the target or the server's trial revision requires fresh consent.
    if (pending && (blocked || pending.id !== row.id || pending.action !== action || pending.token !== trials.token)) {
      trialView.confirmation = null;
    }
    $('trial-change').hidden = !eligible || Boolean(trialView.confirmation);
    $('trial-confirm').hidden = !trialView.confirmation;
    $('trial-request').disabled = Boolean(blocked);
    $('trial-accept').disabled = blocked || !trialView.confirmation;
    if (!eligible) return;
    text('trial-request', restore ? '恢复每日规则' : '切换模拟盘');
    text('trial-eligibility', !restore && trials.active ? '请先在使用中的方案下恢复每日规则。'
      : model.state.position ? '主模拟账户有持仓，空仓后才能切换。'
      : restore ? '主模拟盘正在使用本方案，每日调参仅供参考。'
      : '全部条件已通过。确认切换后才会用于主模拟盘。');
    text('trial-prompt', restore ? '确认停用「' + row.name + '」并恢复每日规则？' : '确认将主模拟盘切换到「' + row.name + '」？');
    text('trial-explanation', restore ? '下次开仓将按当日规则执行，独立对照继续运行。'
      : '切换后，主模拟盘仅采用固定 v2 加上这条改动，不使用每日调参。独立对照继续运行。');
    text('trial-accept', restore ? '确认恢复' : '确认切换');
  }

  function renderTrials(trials) {
    $('trials').hidden = $('trials-link').hidden = !trials;
    if (!trials) { $('trial-alert').hidden = true; trialView.rendered = null; return; }
    const rows = array(trials.rows);
    const { stage } = trialView;
    const baseline = rows.find((row) => row.id === 'base')?.stages?.[stage];
    const candidates = rows.filter((row) => row.id !== 'base');
    const passed = candidates.filter((row) => row.status === 'pass');
    const current = activeTrial();
    const selected = rows.find((row) => row.id === trialView.selected) || current || passed[0] || candidates[0] || rows[0];
    trialView.selected = selected?.id;
    updateTrialControls();
    // The account polls every two seconds. Keep controls, keyboard focus and open checks intact.
    const key = JSON.stringify([stage, trialView.selected, trialView.error, trials]);
    if (key === trialView.rendered) return;
    $('trial-alert').hidden = !current && (!passed.length || !trials.enabled || Boolean(trials.error) || trials.busy);
    classed($('trial-alert'), 'warning', current?.status === 'fail');
    text('trial-alert-text', current
      ? '主模拟盘正在使用「' + current.name + '」' + (current.status === 'fail' ? '，最新检验未通过，可在空仓时恢复每日规则。' : '，每日调参仅供参考。')
      : passed.length + ' 个方案通过整体验收，等待你确认是否切换主模拟盘。');
    renderStudyStatus('trials', trials, trialView.error || trials.error);
    const source = trials.source || {};
    const history = [source.symbol, num(source.bars) !== null && count(source.bars) + ' 根分钟线',
      num(source.days) !== null && count(source.days) + ' 个交易日'].filter(Boolean).join(' · ');
    text('trials-note', (history ? history + '。' : '') + (source.fixed === false ? '近期缓存仅供预览，不计入正式验收。' : '') +
      '各方案按相同成本与固定参数的 v2 比较，不含每日调参。历史按分钟线估算成交，各段分别从空仓开始，历史合计则从头连续回测。样本不足时，盈利仍需验证。');
    if (!selected) { trialView.rendered = key; return; }
    text('trials-period', studyPeriod(trials, stage, baseline));
    document.querySelectorAll('[data-stage]').forEach((button) => {
      const active = button.dataset.stage === stage;
      classed(button, 'selected', active);
      button.setAttribute('aria-pressed', String(active));
    });
    const active = candidates.map((row) => row.stages?.[stage]).filter((s) => s?.trades > 0 && num(s.net) !== null);
    const baseNet = baseline?.trades > 0 ? num(baseline.net) : null;
    const profitable = active.filter((s) => s.net > 0);
    const ahead = profitable.filter((s) => s.net > baseNet);
    const maxSpread = baseNet === null ? 0 : Math.max(0, ...active.map((s) => Math.abs(s.net - baseNet)));
    let outcome = '本阶段暂无新方案的平仓记录';
    if (active.length) {
      outcome = '已平仓的 ' + active.length + ' 个新方案中，' + profitable.length + ' 个净盈利';
      if (baseNet !== null && profitable.length) outcome += '，其中 ' + ahead.length + ' 个跑赢 v2';
      if (active.every((s) => s.net < 0)) {
        outcome = '已平仓的 ' + active.length + ' 个新方案均亏损';
        if (baseNet < 0) outcome += '，其中 ' + active.filter((s) => s.net > baseNet).length + ' 个比 v2 少亏';
      }
    }
    text('trials-outcome', outcome);
    text('trials-progress', '整体验收通过 ' + passed.length + ' / ' + candidates.length);

    const body = $('trials-body');
    rows.forEach((row, index) => {
      const s = row.stages?.[stage] || {};
      const value = s.trades > 0 ? num(s.net) : null;
      const delta = row.id === 'base' || baseNet === null || value === null ? null : value - baseNet;
      const tr = studyRow(body, index, row, { selected, detail: 'trials-detail', key: 'trial', active: trials.active });
      const verdict = cell('');
      verdict.append(trialBadge(row.status));
      const net = amountCell(value);
      if (s.open) net.append(el('span', 'table-secondary', '有未平仓'));
      const difference = amountCell(delta);
      if (delta !== null && maxSpread > 0) {
        const track = el('span', 'trial-delta');
        const bar = el('i');
        const size = Math.abs(delta) / maxSpread * 50;
        bar.style.width = size + '%';
        bar.style.left = (delta < 0 ? 50 - size : 50) + '%';
        track.append(bar);
        difference.append(track);
      }
      tr.append(net, difference, cell(count(s.trades), 'number'), amountCell(s.expectancy), cell(profitFactor(s), 'number'),
        cell(money(s.max_drawdown), 'number'), verdict);
    });
    while (body.rows.length > rows.length) body.deleteRow(-1);
    renderTrialDetail(selected, stage);
    trialView.rendered = key;
  }

  function renderStudyMetrics(prefix, s) {
    const metrics = $(prefix + '-metrics');
    metrics.replaceChildren();
    const metric = (label, value) => {
      const item = el('div');
      item.append(el('dt', '', label), el('dd', '', value));
      metrics.append(item);
    };
    metric('已平仓', count(s.trades) + ' 笔');
    metric('平均每笔净额', signedMoney(s.expectancy));
    if (prefix === 'regimes') metric('平均 R', formatR(s.mean_r));
    metric('盈利因子', profitFactor(s));
    metric('最大回撤', money(s.max_drawdown));
    metric('胜率', num(s.win_rate) !== null && s.trades > 0 ? (s.win_rate * 100).toFixed(1) + '%' : '—');
    metric('平均赚 / 平均亏', money(s.avg_win) + ' / ' + money(s.avg_loss));
    metric('毛盈亏', s.trades > 0 ? signedMoney(s.gross) : '—');
    metric('手续费与佣金', money(s.fees));
    metric('平均每笔毛盈亏', s.trades > 0 ? signedMoney(s.gross / s.trades) : '—');
    metric('平均每笔费用', s.trades > 0 ? money(s.fees / s.trades) : '—');
    metric('剔除最佳日后', s.trades > 0 ? signedMoney(s.without_best) : '—');
    metric('压力测试净额', s.trades > 0 ? signedMoney(s.stress_net) : '—');
  }

  function renderStudyChecks(prefix, row) {
    const neighbors = array(row.neighbors);
    $(prefix + '-neighbors').hidden = !neighbors.length;
    text(prefix + '-neighbors', '选参段相邻参数净盈亏（元）　' + neighbors.map((n) =>
      n.name + '　' + (n.trades > 0 ? signedMoney(n.net) : '—') + '（' + count(n.trades) + ' 笔）').join('　·　'));
    const checks = array(row.checks);
    $(prefix + '-checks').hidden = !checks.length;
    const blocker = checks.find((c) => c.status === 'fail') || checks.find((c) => c.status === 'pending');
    text(prefix + '-caption', (prefix === 'trials' ? '整体验收条件' : '研究检验条件') + '　' + checks.filter((c) => c.status === 'pass').length + ' / ' + checks.length +
      ' 项通过' + (blocker ? '　·　' + blocker.label + '　' + blocker.detail : ''));
    const list = $(prefix + '-gates');
    list.replaceChildren();
    for (const check of checks) {
      const item = el('li');
      const copy = el('div');
      copy.append(el('strong', '', check.label), el('p', '', check.detail));
      item.append(trialBadge(check.status), copy);
      list.append(item);
    }
  }

  function renderTrialDetail(row, stage) {
    const s = row.stages?.[stage] || {};
    $('trials-name').replaceChildren(el('span', '', row.name), trialBadge(row.status));
    text('trials-rule', row.description);
    renderStudyMetrics('trials', s);
    $('trials-stress').hidden = !(s.trades > 0);
    renderStudyChecks('trials', row);
  }

  const regimes = { strong_up: '强势上涨', strong_down: '强势下跌', up: '上涨', down: '下跌',
    range: '区间震荡', transition: '方向不明', shock: '剧烈波动', cold: '指标未就绪' };
  const entryRules = { breakout: '顺势突破', elder: '顺势回调', range: '区间回归' };
  const formatR = (r) => num(r) === null ? '—' : (r > 0 ? '+' : '') + Number(r).toFixed(3) + 'R';

  function theoryResult(message, error = false) {
    text('theory-result', message);
    $('theory-result').hidden = !message;
    classed($('theory-result'), 'warning', error);
  }

  function positionLabel(position) {
    const side = { long: '多头', short: '空头' }[position.side] || '持仓';
    return position.symbol + ' · ' + side + ' ' + count(position.quantity) + ' 手';
  }

  function updateTheoryControls(ready) {
    const dual = model.state?.dual;
    const position = dual?.theory?.position;
    const disabled = !ready || !dual?.enabled || !dual.theory;
    $('theory-start').hidden = Boolean(dual?.running);
    $('theory-start').disabled = disabled || Boolean(dual?.running);
    $('theory-pause').hidden = !dual?.running;
    $('theory-pause').disabled = disabled || !dual?.running;
    $('theory-close').disabled = disabled || !position?.opened_at;
    if (dualView.closing && ($('theory-close').disabled || dualView.closing !== position.opened_at)) {
      dualView.closing = null;
      if (!model.busy) theoryResult('连接或持仓状态已变化，请重新确认理论盘持仓。', true);
    }
    $('theory-confirm').hidden = !dualView.closing;
    $('theory-accept').disabled = !dualView.closing;
    if (dualView.closing) text('theory-prompt', '确认平掉理论盘 ' + positionLabel(position) + '（' + time(position.opened_at, true) + ' 开仓）？');
  }

  const percent = (rate) => num(rate) === null ? '—' : (rate * 100).toFixed(2) + '%';
  function renderBook(book, state, running) {
    const { dual } = state;
    const stats = dual[book];
    const main = book === 'main';
    const prefix = 'dual-' + book + '-';
    const account = stats?.account || (main ? state.account : null);
    const position = stats ? stats.position : main ? state.position : null;
    const name = dual[book + '_name'] || (main ? 'V2 每日调参' : '理论盘 · 分行情组合');
    text(prefix + 'name', main && !name.includes('主盘') ? '主盘 · ' + name : name);
    text(prefix + 'status', running ? (account?.entry_blocked ? '风控限制' : '运行中') : stats || main ? '已暂停开仓' : '未启动');
    $(prefix + 'status').className = 'badge ' + (!running ? 'badge-neutral' : account?.entry_blocked ? 'badge-amber' : 'badge-green');
    const container = $(prefix + 'data');
    container.replaceChildren();
    if (!account) {
      container.append(el('p', 'dual-pending', '主盘空仓后，以主盘当时的权益为起点，单独记录理论盘的成交和费用。'));
      return;
    }
    const values = el('dl');
    const field = (label, value, sign = 0) => {
      const pair = el('div');
      pair.append(el('dt', '', label), el('dd', sign > 0 ? 'positive' : sign < 0 ? 'negative' : '', value));
      values.append(pair);
    };
    field('同期净盈亏（含浮盈亏）', signedMoney(stats?.pnl), stats?.pnl);
    field('当前权益（元）', money(account.equity));
    field('收益率', percent(stats?.return_rate), stats?.return_rate);
    field('平仓净盈亏', signedMoney(stats?.closed_net), stats?.closed_net);
    field('手续费与佣金', money(stats?.fees));
    field('最大回撤', money(stats?.max_drawdown));
    field('平仓笔数', count(stats?.trades));
    field('胜率', percent(stats?.win_rate));
    container.append(values);
    const current = el('p', 'dual-position');
    current.append(el('strong', '', position ? positionLabel(position) : '当前空仓'));
    if (position) {
      current.append('　浮动盈亏 ' + signedMoney(account.unrealized_pnl) + ' 元');
      const plan = [regimes[position.regime], entryRules[position.rule]].filter(Boolean);
      current.append(el('span', '', ['开仓 ' + price(position.entry_price), '止损 ' + price(position.stop_loss), '止盈 ' + price(position.take_profit), ...plan].join('　')));
      if (position.entry_reason) current.append(el('span', '', '开仓依据　' + readableAI(position.entry_reason)));
      if (position.pending_exit) current.append(el('strong', '', '等待原合约可成交盘口平仓'));
    }
    const limit = num(account.planned_risk_per_trade);
    if (limit !== null) current.append(el('span', '', '单笔风险上限 ' + money(limit) + ' 元' + (main ? '' : '，最多为权益的 0.5%')));
    if (!main) {
      const regime = dual.regime ? '当前' + (regimes[dual.regime] || dual.regime) + '。' : '';
      current.append(el('span', '', regime + '强趋势跟突破，普通趋势等回调，震荡做回归。14:55 起尝试平仓。'));
    } else if (state.ai?.daily_rules) {
      current.append(el('span', '', activeTrial() ? '按已选的固定方案执行，每日调参仅供参考。' : '每日生成 V2 参数，盘中逐分钟检查信号。已有持仓沿用开仓规则。'));
    }
    container.append(current);
    const decision = main ? state.ai?.last_decision : dual.last_decision;
    const stamp = dateOf(isoTime(decision));
    const start = dateOf(dual.started_at);
    const latest = el('p', 'dual-decision');
    if (stamp && start && stamp >= start) {
      latest.append(el('strong', '', time(stamp, true) + ' · ' + (actionLabels[decision.action] || statusLabels[decision.action] || decision.action || '最近判断')));
      latest.append('　' + (readableAI(first(decision.execution?.reason, decision.reason)) || '未记录原因'));
    } else latest.textContent = start ? '对比开始后暂无决策' : '等待开始对比';
    if (account.entry_blocked) latest.append(el('span', '', plain(account.entry_block_reason) || '暂停新开仓'));
    container.append(latest);
  }

  function renderDual(state, mainRunning) {
    const { dual } = state;
    $('dual').hidden = $('dual-link').hidden = $('regimes-scope').hidden = !dual;
    text('metric-title', dual ? '主盘净值' : '账户净值');
    text('portfolio-title', dual ? '主盘持仓与成交' : '持仓与成交');
    if (!dual) return;
    const started = Boolean(dual.started_at && dual.main && dual.theory);
    const message = plain(dual.error) || (!started ? '等待理论盘启动' : '');
    $('dual-message').hidden = !message;
    classed($('dual-message'), 'warning', dual.error);
    text('dual-message', message);
    $('dual-start').hidden = !started;
    text('dual-start', '共同起点 ' + time(dual.started_at, true) + ' · 各 ' + money(dual.initial_equity) + ' 元');
    $('dual-gap').hidden = !started || num(dual.delta) === null;
    const bothLost = dual.main?.pnl < 0 && dual.theory?.pnl < 0;
    const gap = bothLost ? (dual.delta > 0 ? '少亏' : '多亏') : (dual.delta > 0 ? '领先' : '落后');
    text('dual-gap', num(dual.delta) === 0 ? '两盘同期盈亏持平'
      : (bothLost ? '两盘都亏损，理论盘' : '理论盘') + gap + ' ' + money(Math.abs(dual.delta)) + ' 元');
    renderBook('main', state, mainRunning);
    renderBook('theory', state, dual.running);
    $('dual-history').hidden = !started;
    if (started && $('dual-history').open) renderDualHistory();
    drawDualChart();
  }

  function renderDualHistory() {
    const { book, record } = dualView;
    const stats = model.state?.dual?.[book];
    if (!stats) return;
    const rows = array(stats[record]).slice(0, 50);
    const key = JSON.stringify([book, record, rows]);
    if (dualView.history === key) return;
    const fills = record === 'fills';
    const label = (book === 'main' ? '主盘' : '理论盘') + '同期' + (fills ? '成交' : '委托');
    $('dual-table').setAttribute('aria-label', label);
    const head = el('tr');
    const columns = fills ? ['成交时间', '合约 / 动作', '价格 / 手数', '手续费与佣金', '平仓净盈亏', '说明']
      : ['委托时间', '合约 / 动作', '价格 / 手数', '状态', '说明'];
    columns.forEach((name, i) => head.append(el('th', i === 2 || (fills && [3, 4].includes(i)) ? 'number' : '', name)));
    $('dual-columns').replaceChildren(head);
    const body = $('dual-rows');
    body.replaceChildren();
    if (!rows.length) emptyTable(body, columns.length, '暂无' + label + '记录');
    for (const item of rows) {
      const row = el('tr');
      const closing = item.action === 'close';
      const action = closing && item.side ? 'close_' + item.side : item.action;
      const rule = [regimes[item.regime], entryRules[item.rule]].filter(Boolean).join(' · ');
      row.append(cell(time(isoTime(item), true)), cell(item.symbol || '—', '', actionLabels[action] || item.action),
        cell(price(first(item.fill_price, item.price, item.limit_price)) + ' / ' + count(item.quantity) + '手', 'number'));
      if (fills) row.append(cell(money(first(item.fees?.total, item.total_fees, item.fees)), 'number'), amountCell(closing ? item.net_pnl : null));
      else row.append(cell(statusLabels[item.status] || item.status || '—'));
      row.append(cell(readableAI(item.reason) || '—', 'table-reason', rule || item.strategy_version));
      body.append(row);
    }
    dualView.history = key;
  }

  function renderRegimes(study) {
    $('regimes').hidden = $('regimes-link').hidden = !study;
    if (!study) { $('regime-alert').hidden = true; regimeView.rendered = null; return; }
    const { stage, selected, error } = regimeView;
    const key = JSON.stringify([stage, selected, error, study]);
    if (key === regimeView.rendered) return;
    const rows = array(study.rows);
    const passed = rows.filter((r) => r.status === 'pass');
    $('regime-alert').hidden = !study.enabled || study.busy || Boolean(study.error) || !passed.length;
    text('regime-alert-text', passed.map((r) => r.name).join('、') + '通过分行情研究检验。主模拟盘仍按原规则执行。');
    const source = study.source || {};
    const plan = rows.find((r) => r.id === selected) || rows[0];
    const stats = (id) => rows.find((r) => r.id === id)?.stages?.[stage];
    const base = stats('base');
    const combo = stats('switch');
    renderStudyStatus('regimes', study, error || study.error);
    text('regimes-current', study.current ? '最近识别 · ' + (regimes[study.current] || study.current) : '等待实时行情');
    const limit = model.state?.risk_limits?.planned_risk_per_trade_cny;
    text('regimes-risk', '日内改版和组合的单笔风险上限，取账户权益（不含浮盈亏）的 0.5% 与' +
      (num(limit) === null ? '账户单笔上限' : ' ' + count(limit) + ' 元') + '中的较小值。不够一手就跳过。');
    text('regimes-note', (source.days ? (source.symbol || 'IF') + ' · ' + count(source.days) + ' 个交易日。' : '') +
      (source.fixed === false ? '近期缓存只供预览。' : '') + '历史行情已经看过，末段仅用于复核。并行模拟从本组启动时另行记录 v2 对照。研究结果不会切换主模拟账户。');
    if (!plan) { regimeView.rendered = key; return; }
    document.querySelectorAll('[data-regime-stage]').forEach((button) => {
      const active = button.dataset.regimeStage === stage;
      classed(button, 'selected', active);
      button.setAttribute('aria-pressed', String(active));
    });
    text('regimes-period', studyPeriod(study, stage, base));
    const intraday = ['breakout', 'elder', 'range', 'switch'].map(stats);
    const allLost = intraday.every((s) => s?.trades > 0 && s.net < 0);
    const outcome = combo?.trades > 0 && num(combo.net) !== null
      ? '切换组合净' + (combo.net > 0 ? '赚 ' : combo.net < 0 ? '亏 ' : '盈亏 ') + money(Math.abs(combo.net)) + ' 元'
      : '切换组合暂无平仓记录';
    text('regimes-outcome', (allLost ? '四套日内方案均亏损，' : '') + outcome);
    let comparison = '等待组合与本组 v2 均有平仓记录';
    if (base?.trades > 0 && combo?.trades > 0 && num(base.net) !== null && num(combo.net) !== null) {
      const delta = combo.net - base.net;
      comparison = base.net < 0 && combo.net < 0 && delta !== 0
        ? '组合比固定 v2 ' + (delta > 0 ? '少亏 ' : '多亏 ') + money(Math.abs(delta)) + ' 元'
        : '相对本组 v2 的净额差 ' + signedMoney(delta) + ' 元';
      comparison += '，平仓 ' + count(combo.trades) + ' 笔，v2 平仓 ' + count(base.trades) + ' 笔';
    }
    text('regimes-comparison', comparison);
    const body = $('regimes-body');
    rows.forEach((row, index) => {
      const tr = studyRow(body, index, row, { selected: plan, detail: 'regimes-detail', key: 'rule' });
      const s = row.stages?.[stage];
      const verdict = cell('');
      verdict.append(trialBadge(row.status));
      let empty = '无成交';
      if (!s) empty = stage === 'forward' && row.status === 'reference' ? '仅历史' : '待回测';
      else if (s.open) empty = '尚未平仓';
      else if (s.risk_rejected > 0 && s.risk_rejected === s.signals) empty = '风险超限';
      else if (s.ratio_rejected > 0 && s.ratio_rejected === s.signals) empty = '盈亏比不足';
      else if (s.ready_days === 0 && row.status === 'reference') empty = '天数不足';
      const net = s?.trades > 0 ? amountCell(s.net) : cell(empty, 'number no-trade');
      if (s?.open && s.trades > 0) net.append(el('span', 'table-secondary', '有未平仓'));
      tr.append(net, amountCell(s?.mean_r, formatR), cell(count(s?.trades), 'number'), amountCell(s?.expectancy),
        cell(profitFactor(s || {}), 'number'), cell(money(s?.max_drawdown), 'number'), verdict);
    });
    while (body.rows.length > rows.length) body.deleteRow(-1);
    renderRegimeDetail(plan, stage);
    regimeView.rendered = key;
  }

  function renderRegimeDetail(plan, stage) {
    const s = plan.stages?.[stage];
    $('regimes-name').replaceChildren(el('span', '', plan.name), trialBadge(plan.status));
    let explanation = '';
    if (plan.status === 'reference') explanation = 'N 是按 20 日周期平滑计算的每日真实波幅，2N 是它的两倍。';
    if (plan.id === 'elder') explanation = 'EMA13 是更重视近期价格的 13 根均线。力度指数用收盘价变动和成交量衡量买卖力度。';
    if (plan.id === 'elder' || plan.id === 'range') explanation += 'ATR14 是最近 14 根 K 线的平均真实波幅。';
    text('regimes-rule', (plan.description || '') + explanation);
    const counts = [];
    if (!s) counts.push(stage === 'forward' && plan.status === 'reference' ? '日线规则仅作历史对照，不参加并行模拟。' : '等待本阶段数据。');
    if (plan.id !== 'base') {
      if (num(s?.ready_days) !== null) counts.push('指标就绪 ' + count(s.ready_days) + ' 天');
      if (s?.filtered > 0) counts.push('先按上次盈利过滤 ' + count(s.filtered) + ' 次');
      if (num(s?.signals) !== null) counts.push((s.filtered > 0 ? '过滤后信号 ' : '信号 ') + count(s.signals) + ' 次');
      for (const [field, reason] of [['risk_rejected', '风险超限'], ['ratio_rejected', '净盈亏比不足'],
        ['other_rejected', '冷却、尾盘等限制'], ['margin_rejected', '保证金不足'], ['daily_rejected', '当日亏损限制'],
        ['unit_rejected', '一手超过单位风险上限']]) {
        if (s?.[field] > 0) counts.push(reason + ' ' + count(s[field]) + ' 次');
      }
      if (num(s?.min_risk) !== null) counts.push('最低单手计划风险 ' + money(s.min_risk) + ' 元');
    }
    if (s && !s.trades) counts.push(s.open ? '持仓尚未平仓' : '无成交，不计盈利');
    text('regimes-signals', counts.join(' · '));
    $('regimes-signals').hidden = !counts.length;
    $('regimes-metrics').hidden = !s?.trades;
    if (s?.trades) renderStudyMetrics('regimes', s);
    const groups = $('regimes-groups');
    groups.replaceChildren();
    if (s?.trades) {
      addBreakdown(groups, '按入场时的行情', s.by_regime, regimes);
      if (plan.id === 'switch') addBreakdown(groups, '按实际入场规则', s.by_rule, entryRules, true);
    }
    renderStudyChecks('regimes', plan);
  }

  function addBreakdown(container, label, groups, names, includeEmpty = false) {
    const keys = [...new Set([...Object.keys(names), ...Object.keys(groups || {})])].filter((k) => includeEmpty || groups?.[k]?.trades > 0);
    if (!keys.length) return;
    const table = el('table', 'regime-breakdown');
    table.append(el('caption', '', label));
    const head = el('thead');
    const headers = head.insertRow();
    for (const [index, title] of ['分类', '笔数', '净盈亏（元）', '平均 R'].entries()) {
      const heading = el('th', index ? 'number' : '', title);
      heading.scope = 'col';
      headers.append(heading);
    }
    const body = el('tbody');
    for (const key of keys) {
      const s = groups?.[key] || { trades: 0, net: null, mean_r: null };
      body.insertRow().append(cell(names[key] || key), cell(count(s.trades), 'number'), amountCell(s.net), amountCell(s.mean_r, formatR));
    }
    table.append(head, body);
    container.append(table);
  }

  function renderStrategy(strategy) {
    const current = strategy.current || strategy.active || {};
    text('strategy-version', first(current.version, current.id, strategy.current_version, '等待策略'));
    text('strategy-name', first(current.name, strategy.name, current.version ? '顺势波段策略' : '等待策略信息'));
    const parameters = current.parameters || current.params || {};
    let description = plain(first(current.description, current.summary, strategy.description));
    if (!description && Object.keys(parameters).length) {
      const parts = [];
      const fast = first(parameters.fast_ma, parameters.fast_period, parameters.trend_fast);
      const slow = first(parameters.slow_ma, parameters.slow_period, parameters.trend_slow);
      const atr = first(parameters.atr_multiplier, parameters.stop_atr_multiple, parameters.stop_atr_multiplier);
      if (fast !== undefined && slow !== undefined) parts.push('趋势均线 ' + fast + ' / ' + slow);
      if (atr !== undefined) parts.push('波动止损 ' + atr + ' 倍');
      description = parts.join(' · ');
    }
    text('strategy-description', description || '新策略经独立验证和并行模拟后才会启用；既有持仓保留开仓时的管理计划。');
    const dailyMode = strategy.mode === 'daily';
    text('strategy-title', dailyMode ? activeTrial() ? '固定规则与今日市场参考' : '今日规则与市场依据' : '策略迭代');
    text('strategy-nav-label', dailyMode ? '今日规则' : '策略迭代');
    text('strategy-kicker', dailyMode ? 'DAILY RULES' : 'STRATEGY EVOLUTION');
    $('evolution-steps').hidden = dailyMode;
    $('strategy').parentElement.classList.toggle('daily-strategy-layout', dailyMode);
    const parametersOpen = $('strategy-candidates').querySelector('.daily-parameters')?.open ?? true;
    const originalMarketOpen = $('strategy-candidates').querySelector('.original-market')?.open ?? false;
    const container = $('strategy-candidates'); container.replaceChildren();
    if (dailyMode) {
      renderDailyStrategy(strategy, container, parametersOpen, originalMarketOpen);
      return;
    }
    const candidates = array(first(strategy.candidates, strategy.pending_candidates));
    if (!candidates.length) container.append(el('p', 'empty-description', plain(first(strategy.message, strategy.wait_reason)) || '暂无候选策略，等待数据积累。'));
    for (const raw of candidates.slice(0, 4)) {
      const candidate = unpack(raw); const row = el('div', 'candidate-row'); const copy = el('div');
      copy.append(el('strong', '', first(candidate.version, candidate.name, candidate.id, '候选策略')));
      const stats = [];
      const sampleCount = first(candidate.trade_count, candidate.trades, candidate.sample_size, candidate.validation?.trade_count, candidate.metrics?.candidate?.trades);
      if (num(sampleCount) !== null) stats.push('验证交易 ' + count(sampleCount) + ' 笔');
      const shadowCount = first(candidate.shadow_trades, candidate.shadow_trade_count, candidate.shadow?.candidate?.trades);
      if (num(shadowCount) !== null) stats.push('影子交易 ' + count(shadowCount) + ' 笔');
      const reason = plain(first(candidate.reason, candidate.message, candidate.validation?.reason, candidate.description));
      copy.append(el('p', '', [reason, stats.join(' · ')].filter(Boolean).join(' · ') || '等待足够数据完成独立验证'));
      const status = first(candidate.status, candidate.stage, 'waiting');
      row.append(copy, el('span', 'badge ' + (status === 'promoted' || status === 'passed' ? 'badge-green' : status === 'rejected' || status === 'rolled_back' ? 'badge-amber' : 'badge-neutral'), statusLabels[status] || '验证中')); container.append(row);
    }
    text('strategy-state', plain(first(strategy.last_review?.message, strategy.last_review?.reason, strategy.last_event, strategy.last_update_message, strategy.rollback_reason)) || '仓位、亏损上限与成本假设独立于策略优化。');
  }

  function renderDailyStrategy(strategy, container, parametersOpen, originalMarketOpen) {
    const daily = strategy.daily;
    const base = { ...strategy.base.parameters, ...strategy.base.execution };
    const current = { ...daily.strategy.parameters, ...daily.strategy.execution };
    const labels = { trend_fast: '5分钟快均线', trend_slow: '5分钟慢均线', entry_ma: '1分钟入场均线', atr_period: 'ATR窗口',
      stop_atr: '止损ATR倍数', reward_risk: '目标毛盈亏比', pullback_atr: '回调ATR容差', min_trend_atr: '最小趋势ATR差',
      loss_cooldown_minutes: '亏损后冷却（分钟）', minimum_net_reward_risk: '最低净盈亏比' };
    const parameters = el('details', 'daily-parameters');
    parameters.open = parametersOpen;
    parameters.append(el('summary', '', 'v2 基础参数与今日参数' + (activeTrial() ? '（仅供参考）' : '')));
    const table = el('table'); const head = el('thead'); const headings = el('tr');
    for (const name of ['参数', 'v2 基础', '今日']) headings.append(el('th', '', name));
    head.append(headings); table.append(head);
    const body = el('tbody');
    for (const [name, value] of Object.entries(current)) {
      const row = el('tr', value !== base[name] ? 'parameter-changed' : '');
      row.append(cell(labels[name] || name), cell(base[name], 'number'), cell(value, 'number'));
      body.append(row);
    }
    table.append(body); parameters.append(table); container.append(parameters);
    container.append(el('p', 'daily-meta', daily.status === 'ready'
      ? (daily.changes.length ? '今日调整 ' + daily.changes.length + ' 项参数。' : '今日采用 v2 基础参数。')
      : daily.message));
    const original = daily.market;
    const latest = strategy.latest_market || original;
    if (array(latest?.factors).length) {
      const total = latest.factors.length;
      const available = latest.factors.filter(factor => factor.status === 'available').length;
      container.append(el('h3', 'daily-subheading', '全球市场快照'), el('p', 'daily-meta',
        `${available}/${total} 项可用 · ` + (strategy.latest_market ? '最近补采于 ' : '生成规则时采集于 ') + time(latest.as_of, true) + ' · 报价时间均为北京时间'));
      container.append(marketFactors(latest.factors));
    }
    if (strategy.latest_market && array(original?.factors).length) {
      const archive = el('details', 'daily-parameters original-market');
      archive.open = originalMarketOpen;
      archive.append(el('summary', '', '查看生成规则时的快照 · ' + time(original.as_of, true)), marketFactors(original.factors));
      container.append(archive);
    }
    if (array(daily.evidence).length) {
      container.append(el('h3', 'daily-subheading', '生成规则时的判断依据'));
      const evidence = el('ul', 'daily-evidence');
      for (const item of daily.evidence) {
        const factor = array(original?.factors).find((value) => value.id === item.factor);
        evidence.append(el('li', '', (factor?.name || item.factor) + ' · ' + item.interpretation));
      }
      container.append(evidence);
    }
    const limits = [...new Set([...array(original?.limitations), ...array(daily.limitations)])];
    if (limits.length) container.append(el('p', 'daily-limitations', '生成规则时的数据限制：' + limits.join(' ')));
    text('strategy-state', daily.message + (daily.valid_until ? ' 适用至 ' + time(daily.valid_until, true) + '。' : ''));
  }

  function marketFactors(factors) {
    const grid = el('div', 'factor-grid');
    const providers = { sina: '新浪财经', yahoo: 'Yahoo Finance', cboe: 'Cboe', eastmoney: '东方财富' };
    for (const factor of factors) {
      const item = el('article', 'factor-card');
      item.append(el('h4', '', factor.name));
      const value = num(factor.value);
      const change = num(factor.change_pct);
      const factorFormat = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: factor.id === 'usdcnh' ? 4 : 3 });
      item.append(el('strong', '', value === null ? '暂缺' : factorFormat.format(value) + ' ' + factor.unit));
      item.append(el('span', change > 0 ? 'positive' : change < 0 ? 'negative' : '', change === null ? '日变动未知' : '日变动 ' + (change > 0 ? '+' : '') + money(change) + '%'));
      const fiveSessionChange = num(factor.five_session_change_pct);
      if (fiveSessionChange !== null) item.append(el('p', '', '近5个交易时段 ' + (fiveSessionChange > 0 ? '+' : '') + money(fiveSessionChange) + '%'));
      item.append(el('p', '', time(factor.observed_at, true) + ' · ' + ({ available: '可用', stale: '已过时', unavailable: '获取失败' }[factor.status] || '待核验')));
      if (num(factor.age_hours) !== null) item.append(el('p', '', '距获取时间 ' + factor.age_hours + ' 小时'));
      const source = el('a', 'factor-source', providers[factor.provider] || '数据来源');
      try {
        const url = new URL(factor.source_url);
        if (url.protocol === 'https:' && ['hq.sinajs.cn', 'query1.finance.yahoo.com', 'query2.finance.yahoo.com', 'cdn.cboe.com', 'push2.eastmoney.com'].includes(url.hostname)) {
          source.href = url.href; source.target = '_blank'; source.rel = 'noopener noreferrer';
          source.append(' ↗');
        }
      } catch (_) { /* Keep the provider label when no valid source URL is available. */ }
      item.append(source); grid.append(item);
    }
    return grid;
  }

  function renderReviews(input) {
    const reviews = Array.isArray(input) ? input : input?.latest ? [input.latest] : input && typeof input === 'object' && Object.keys(input).length ? [input] : [];
    const container = $('review-content'); container.replaceChildren(); container.classList.toggle('has-review', reviews.length > 0);
    if (!reviews.length) {
      container.append(el('div', 'review-empty-icon', '▧'), el('strong', '', '等待第一份交易复盘'), el('p', '', '收盘后汇总成交、费用、风险与策略表现，形成可追溯的改进记录。')); return;
    }
    const review = unpack(reviews[0]);
    container.append(el('div', 'review-date', first(review.trading_day, review.date, time(isoTime(review), true))));
    const summary = plain(first(review.summary, review.review, review.analysis, review.message, review.content, review));
    container.append(el('div', 'review-summary', summary || '复盘已记录，等待内容同步。'));
    for (const [key, label] of [['trading_review', '交易表现'], ['risk_review', '风险复盘']]) {
      if (review[key]) { container.append(el('h3', 'review-subheading', label), el('div', 'review-summary', plain(review[key]))); }
    }
    const suggestions = array(first(review.improvement_focus, review.suggestions, review.improvements, review.lessons, review.recommendations));
    if (suggestions.length) { const list = el('ul', 'review-list'); for (const suggestion of suggestions.slice(0, 5)) list.append(el('li', '', plain(suggestion))); container.append(list); }
  }

  function renderAssumptions(cost, account, risk) {
    const limits = $('risk-limits'); limits.replaceChildren();
    const addLimit = (label, value) => { const item = el('div'); item.append(el('span', '', label), el('strong', '', value)); limits.append(item); };
    addLimit('最大持仓', count(first(risk.max_position_contracts, account.max_position_contracts, 1)) + ' 手');
    addLimit('单笔计划风险', money(first(risk.planned_risk_per_trade_cny, account.planned_risk_per_trade_cny, account.risk_per_trade_limit)) + ' 元');
    addLimit('当日停止开仓线', money(first(risk.daily_loss_stop_new_entries_cny, account.daily_loss_limit, account.daily_loss_stop_new_entries_cny)) + ' 元');
    const container = $('cost-details'); container.replaceChildren();
    const hasCost = cost && typeof cost === 'object' && Object.keys(cost).length > 0;
    if (!hasCost) { container.append(el('p', 'empty-description', '正在读取费用、滑点与保证金假设。')); return; }
    const rates = cost.fee_rates || cost.exchange_fee_rates || {};
    const add = (label, value, note = '') => { const row = el('div', 'cost-row'); const labelEl = el('span', '', label); if (note) labelEl.append(el('span', 'cost-note', ' · ' + note)); row.append(labelEl, el('strong', '', value)); container.append(row); };
    const rateText = (value) => num(value) === null ? '—' : '成交金额的万分之 ' + (Number(value) * 10000).toFixed(2);
    add('费用假设版本', first(cost.assumption_version, cost.version, '未标注'));
    if (Object.keys(rates).length) {
      add('开仓手续费假设', rateText(rates.open));
      add('当天平仓手续费假设', rateText(first(rates.close_today, rates.close_intraday)));
      add('历史仓位平仓手续费假设', rateText(first(rates.close_previous, rates.close_overnight)));
    }
    if (num(first(cost.broker_commission_cny_per_side, cost.commission_per_side)) !== null) add('附加佣金', money(first(cost.broker_commission_cny_per_side, cost.commission_per_side)) + ' 元 / 手 / 边');
    if (num(cost.slippage_ticks) !== null) add('额外不利滑点', cost.slippage_ticks + ' 跳 / 边', '价差已计入成交价');
    if (num(cost.margin_rate) !== null) add('保证金假设比例', (Number(cost.margin_rate) * 100).toFixed(0) + '%');
    if (cost.description) add('假设说明', plain(cost.description));
  }

  function renderEvents(input) {
    const events = array(input); const container = $('events-list'); container.replaceChildren();
    if (!events.length) { container.append(el('p', 'empty-description', '暂无运行记录。')); return; }
    for (const raw of events.slice(0, 30)) {
      const event = unpack(raw); const kind = String(first(event.kind, event.level, event.type, ''));
      const style = /fail|error|reject/.test(kind) ? 'error' : /risk|warn|block/.test(kind) ? 'warning' : '';
      const row = el('div', 'event-item ' + style); row.append(el('i'), el('p', '', readableAI(first(event.message, event.reason, event.description, event.title)) || statusLabels[kind] || kind || '运行状态更新'), el('time', '', time(isoTime(event)))); container.append(row);
    }
  }

  function updateClock() {
    const now = new Date(Date.now() + model.clockOffset);
    text('server-clock', timeFormat.format(now));
    const state = model.state;
    if (!state) return;
    const quoteDate = dateOf(state.market?.quote?.datetime);
    const age = quoteDate ? (now.getTime() - quoteDate.getTime()) / 1000 : null;
    const open = Boolean(first(state.calendar?.session_open, state.market?.session?.open, state.market?.session?.is_open, false));
    if (age !== null) text('quote-age', !open ? '休市行情快照' : age < -2 ? '行情时钟待校验' : age <= 10 ? '行情年龄 ' + Math.max(0, age).toFixed(1) + ' 秒' : '行情已过时 · ' + (age < 60 ? Math.floor(age) + ' 秒' : Math.floor(age / 60) + ' 分钟'));
    else text('quote-age', '数据时效待确认');
    $('freshness-dot').className = 'status-dot' + (age !== null && age >= -2 && age <= 10 && open ? ' live' : age !== null && open ? ' warning' : '');
    const nextDate = dateOf(state.ai?.next_analysis_at);
    const running = Boolean(first(state.runtime?.running, state.runtime?.auto_trading_enabled, false));
    if (state.ai?.daily_rules && !state.ai.daily_rules.active) text('next-analysis', '等待今日规则');
    else if (!state.ai?.daily_rules && (state.runtime?.model_busy || ['analyzing', 'running'].includes(state.ai?.status))) text('next-analysis', '模型任务进行中');
    else if (!running) text('next-analysis', '自动模拟已暂停');
    else if (!open) text('next-analysis', '等待交易时段');
    else if (nextDate) { const seconds = Math.max(0, Math.ceil((nextDate.getTime() - now.getTime()) / 1000)); text('next-analysis', seconds > 0 ? seconds + ' 秒后' : '等待本地信号检查'); }
    else text('next-analysis', '等待本地交易信号');
  }

  function validBars() {
    const market = model.state?.market || {};
    const raw = model.period === 5 ? first(market.bars_5m, market.bars5, []) : first(market.bars_1m, market.bars1, []);
    return array(raw).filter((bar) => ['open', 'high', 'low', 'close'].every((key) => num(bar[key]) !== null && Number(bar[key]) > 0)).slice(-100);
  }

  function canvasContext(canvas) {
    const box = canvas.getBoundingClientRect();
    if (!box.width || !box.height) return null;
    const ratio = Math.min(window.devicePixelRatio || 1, 2);
    if (canvas.width !== Math.round(box.width * ratio) || canvas.height !== Math.round(box.height * ratio)) {
      canvas.width = Math.round(box.width * ratio); canvas.height = Math.round(box.height * ratio);
    }
    const ctx = canvas.getContext('2d'); ctx.setTransform(ratio, 0, 0, ratio, 0, 0); ctx.clearRect(0, 0, box.width, box.height);
    return { ctx, width: box.width, height: box.height };
  }

  function drawChart() {
    const view = canvasContext($('market-chart')); if (!view) return;
    const { ctx, width, height } = view; const bars = validBars();
    $('chart-empty').hidden = bars.length > 0;
    text('chart-bar-count', bars.length ? bars.length + ' 根K线' : '等待K线');
    const left = 10; const right = width < 400 ? 51 : 62; const top = 15; const bottom = 29;
    const chartWidth = Math.max(1, width - left - right); const plotBottom = height - bottom; const priceHeight = (plotBottom - top) * 0.76;
    const volumeTop = top + priceHeight + 15; const volumeHeight = Math.max(12, plotBottom - volumeTop);
    ctx.font = '9px "Segoe UI", sans-serif'; ctx.textBaseline = 'middle';
    ctx.strokeStyle = '#edf1f7'; ctx.lineWidth = 1;
    for (let index = 0; index <= 4; index += 1) { const y = top + index / 4 * priceHeight; ctx.beginPath(); ctx.moveTo(left, y + 0.5); ctx.lineTo(left + chartWidth, y + 0.5); ctx.stroke(); }
    ctx.fillStyle = '#b2bfd0'; ctx.font = '8px "Segoe UI", sans-serif'; ctx.fillText('VOL', left, volumeTop - 3);
    if (!bars.length) { $('chart-tooltip').hidden = true; return; }
    let high = Math.max(...bars.map((bar) => Number(bar.high))); let low = Math.min(...bars.map((bar) => Number(bar.low)));
    const padding = Math.max((high - low) * 0.12, Number(model.state?.market?.quote?.price_tick) || 0.2) * 2;
    high += padding; low -= padding;
    const yAt = (value) => top + (high - value) / (high - low) * priceHeight;
    ctx.fillStyle = '#a9b6c9'; ctx.font = '9px "Segoe UI", sans-serif'; ctx.textAlign = 'left';
    for (let index = 0; index <= 4; index += 1) { const value = high - index / 4 * (high - low); ctx.fillText(value.toFixed(1), left + chartWidth + 9, top + index / 4 * priceHeight); }
    const step = chartWidth / Math.max(bars.length, 20); const bodyWidth = Math.max(2, Math.min(11, step * 0.64));
    const xAt = (index) => left + step * (index + 0.5);
    const maxVolume = Math.max(1, ...bars.map((bar) => Number(bar.volume) || 0));
    bars.forEach((bar, index) => {
      const color = Number(bar.close) >= Number(bar.open) ? '#d86770' : '#399c84'; const x = xAt(index);
      ctx.strokeStyle = color; ctx.fillStyle = color; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(Math.round(x) + 0.5, yAt(Number(bar.high))); ctx.lineTo(Math.round(x) + 0.5, yAt(Number(bar.low))); ctx.stroke();
      const bodyTop = yAt(Math.max(Number(bar.open), Number(bar.close))); const bodyHeight = Math.max(1, Math.abs(yAt(Number(bar.open)) - yAt(Number(bar.close))));
      ctx.fillRect(x - bodyWidth / 2, bodyTop, bodyWidth, bodyHeight);
      const volHeight = Math.max(1, ((Number(bar.volume) || 0) / maxVolume) * volumeHeight);
      ctx.globalAlpha = 0.28; ctx.fillRect(x - bodyWidth / 2, plotBottom - volHeight, bodyWidth, volHeight); ctx.globalAlpha = 1;
    });
    ctx.font = '8px "Segoe UI", sans-serif'; ctx.fillStyle = '#aab7ca'; ctx.textAlign = 'center';
    const labelEvery = Math.max(1, Math.ceil(bars.length / (width < 400 ? 4 : 6)));
    bars.forEach((bar, index) => { if (index % labelEvery === 0) { const date = dateOf(first(bar.datetime, bar.timestamp, bar.time)); if (date) ctx.fillText(minuteFormat.format(date), xAt(index), height - 11); } });
    const quotePrice = num(model.state?.market?.quote?.last_price);
    if (quotePrice !== null && quotePrice >= low && quotePrice <= high) {
      const y = yAt(quotePrice); ctx.strokeStyle = '#9badc53d'; ctx.setLineDash([4, 4]); ctx.beginPath(); ctx.moveTo(left, y); ctx.lineTo(left + chartWidth, y); ctx.stroke(); ctx.setLineDash([]);
      ctx.fillStyle = '#8b9db9'; ctx.fillRect(left + chartWidth + 3, y - 9, right - 6, 18); ctx.fillStyle = '#fff'; ctx.textAlign = 'center'; ctx.font = '8px "Segoe UI", sans-serif'; ctx.fillText(quotePrice.toFixed(1), left + chartWidth + right / 2, y);
    }
    if (model.hover >= 0 && model.hover < bars.length) {
      const bar = bars[model.hover]; const x = xAt(model.hover); const y = yAt(Number(bar.close)); ctx.strokeStyle = '#879ab7'; ctx.lineWidth = 0.7; ctx.setLineDash([3, 4]);
      ctx.beginPath(); ctx.moveTo(x, top); ctx.lineTo(x, plotBottom); ctx.moveTo(left, y); ctx.lineTo(left + chartWidth, y); ctx.stroke(); ctx.setLineDash([]);
      const tooltip = $('chart-tooltip'); tooltip.hidden = false;
      tooltip.textContent = time(first(bar.datetime, bar.timestamp, bar.time), true) + '\n开 ' + price(bar.open) + '　高 ' + price(bar.high) + '　低 ' + price(bar.low) + '　收 ' + price(bar.close) + '\n成交量 ' + count(bar.volume);
    } else $('chart-tooltip').hidden = true;
  }

  function drawDualChart() {
    const dual = model.state?.dual;
    if (!dual?.main || !dual.theory || !dual.started_at) {
      $('dual-plot').hidden = $('dual-empty').hidden = true;
      return;
    }
    const books = [dual.main, dual.theory];
    const hasFills = books.some((s) => s.trades || s.position || array(s.fills).length);
    const series = books.map((s) => array(s.curve).map((point) => ({
      t: dateOf(point.time)?.getTime(), value: num(point.pnl),
    })).filter((p) => Number.isFinite(p.t) && p.value !== null));
    const points = series.flat();
    const start = Math.min(...points.map((p) => p.t));
    const end = Math.max(...points.map((p) => p.t));
    const show = hasFills && end > start && series.every((line) => line.length >= 2);
    $('dual-plot').hidden = !show;
    $('dual-empty').hidden = show;
    if (!show) {
      text('dual-empty', hasFills ? '等待两盘积累同期权益采样。' : '两盘同期均无成交。首笔成交后显示盈亏曲线。');
      return;
    }
    const view = canvasContext($('dual-chart'));
    if (!view) return;
    const { ctx, width, height } = view;
    const high = Math.max(0, ...points.map((p) => p.value));
    const low = Math.min(0, ...points.map((p) => p.value));
    const x = (t) => 72 + (t - start) / (end - start) * (width - 78);
    const y = (value) => high === low ? height / 2 : 12 + (high - value) / (high - low) * (height - 44);
    ctx.font = '10px "Segoe UI", sans-serif';
    ctx.fillStyle = '#61708a'; ctx.textBaseline = 'middle'; ctx.textAlign = 'right';
    ctx.lineWidth = 1;
    for (const value of new Set([0, high, low])) {
      if (value && Math.abs(y(value) - y(0)) < 13) continue;
      ctx.strokeStyle = value ? '#edf1f7' : '#cdd8ea';
      ctx.beginPath(); ctx.moveTo(72, y(value)); ctx.lineTo(width - 6, y(value)); ctx.stroke();
      ctx.fillText(money(value), 64, y(value), 62);
    }
    ctx.fillText(time(end, true), width - 6, height - 10);
    ctx.textAlign = 'left'; ctx.fillText(time(start, true), width < 295 ? 0 : 72, height - 10);
    series.forEach((line, index) => {
      ctx.strokeStyle = index ? '#8351b8' : '#3765e9';
      ctx.lineWidth = 2;
      ctx.setLineDash(index ? [6, 4] : []);
      ctx.beginPath();
      line.forEach((p, i) => i ? ctx.lineTo(x(p.t), y(p.value)) : ctx.moveTo(x(p.t), y(p.value)));
      ctx.stroke();
    });
    ctx.setLineDash([]);
  }

  function drawSparkline() {
    const view = canvasContext($('equity-sparkline')); if (!view) return;
    const { ctx, width, height } = view;
    const points = array(model.state?.equity_curve).map((point) => num(typeof point === 'number' ? point : first(point.equity, point.balance, point.value))).filter((point) => point !== null).slice(-80);
    if (!points.length) return;
    if (points.length === 1) { ctx.strokeStyle = '#90a8d5'; ctx.lineWidth = 1.3; ctx.beginPath(); ctx.moveTo(0, height / 2); ctx.lineTo(width, height / 2); ctx.stroke(); return; }
    const high = Math.max(...points); const low = Math.min(...points); const span = Math.max(1, high - low);
    ctx.strokeStyle = '#90a8d5'; ctx.lineWidth = 1.3; ctx.beginPath();
    points.forEach((value, index) => { const x = points.length === 1 ? 0 : index / (points.length - 1) * width; const y = 4 + (high - value) / span * (height - 8); if (index === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y); });
    ctx.stroke();
  }

  document.querySelectorAll('[data-action]').forEach((button) => button.addEventListener('click', () => control(button.dataset.action)));
  $('theory-close').addEventListener('click', () => {
    if ($('theory-close').disabled) return;
    dualView.closing = model.state.dual.theory.position.opened_at;
    theoryResult('');
    updateControls();
    $('theory-cancel').focus();
  });
  $('theory-cancel').addEventListener('click', () => {
    dualView.closing = null;
    updateControls();
    $('theory-close').focus();
  });
  $('theory-accept').addEventListener('click', () => {
    updateControls();
    if (dualView.closing) control('theory_close', { position_id: dualView.closing });
  });
  $('dual-history').addEventListener('toggle', () => {
    if ($('dual-history').open) renderDualHistory();
  });
  for (const key of ['book', 'record']) {
    const buttons = document.querySelectorAll('[data-' + key + ']');
    buttons.forEach((button) => button.addEventListener('click', () => {
      dualView[key] = button.dataset[key];
      buttons.forEach((item) => {
        classed(item, 'selected', item === button);
        item.setAttribute('aria-pressed', String(item === button));
      });
      renderDualHistory();
    }));
  }
  document.querySelectorAll('[data-stage]').forEach((button) => button.addEventListener('click', () => {
    trialView.confirmation = null;
    trialView.stage = button.dataset.stage;
    renderTrials(model.state?.trials);
  }));
  $('trial-alert').addEventListener('click', () => {
    trialView.confirmation = null;
    trialView.selected = null;
    renderTrials(model.state?.trials);
    document.querySelectorAll('.nav-link').forEach((link) => classed(link, 'active', link.id === 'trials-link'));
  });
  $('trial-request').addEventListener('click', () => {
    updateTrialControls();
    if ($('trial-request').disabled) return;
    const { active, token } = model.state.trials;
    trialView.confirmation = { action: active ? 'restore' : 'adopt', id: trialView.selected, token };
    updateTrialControls();
    $('trial-cancel').focus();
  });
  $('trial-cancel').addEventListener('click', () => {
    trialView.confirmation = null;
    updateTrialControls();
    $('trial-request').focus();
  });
  $('trial-accept').addEventListener('click', () => {
    updateTrialControls();
    const change = trialView.confirmation;
    if (change && !$('trial-accept').disabled) control(change.action, change);
  });
  $('trials-body').addEventListener('click', (event) => {
    const button = event.target.closest('tr')?.querySelector('[data-trial]');
    if (button) {
      trialView.confirmation = null;
      trialView.selected = button.dataset.trial;
      renderTrials(model.state?.trials);
    }
  });
  document.querySelectorAll('[data-regime-stage]').forEach((button) => button.addEventListener('click', () => {
    regimeView.stage = button.dataset.regimeStage;
    renderRegimes(model.state?.regimes);
  }));
  $('regime-alert').addEventListener('click', () => {
    regimeView.selected = array(model.state?.regimes?.rows).find((r) => r.status === 'pass')?.id || 'switch';
    renderRegimes(model.state?.regimes);
    document.querySelectorAll('.nav-link').forEach((link) => classed(link, 'active', link.id === 'regimes-link'));
  });
  $('regimes-body').addEventListener('click', (event) => {
    const button = event.target.closest('tr')?.querySelector('[data-rule]');
    if (button) {
      regimeView.selected = button.dataset.rule;
      renderRegimes(model.state?.regimes);
    }
  });
  $('close-button').addEventListener('click', () => { $('close-confirm').hidden = false; $('confirm-close').focus(); });
  $('cancel-close').addEventListener('click', () => { $('close-confirm').hidden = true; $('close-button').focus(); });
  $('confirm-close').addEventListener('click', () => control('close'));
  document.querySelectorAll('[data-period]').forEach((button) => button.addEventListener('click', () => {
    model.period = Number(button.dataset.period); model.hover = -1;
    document.querySelectorAll('[data-period]').forEach((item) => { const active = item === button; item.classList.toggle('selected', active); item.setAttribute('aria-pressed', String(active)); }); drawChart();
  }));
  document.querySelectorAll('[data-table]').forEach((button) => button.addEventListener('click', () => {
    document.querySelectorAll('[data-table]').forEach((item) => { const selected = item === button; item.classList.toggle('selected', selected); item.setAttribute('aria-selected', String(selected)); $(item.dataset.table + '-view').hidden = !selected; });
  }));
  document.querySelectorAll('.nav-link').forEach((link) => link.addEventListener('click', () => { document.querySelectorAll('.nav-link').forEach((item) => item.classList.toggle('active', item === link)); }));
  $('market-chart').addEventListener('mousemove', (event) => {
    const canvas = $('market-chart'); const box = canvas.getBoundingClientRect(); const right = box.width < 400 ? 51 : 62; const bars = validBars();
    const step = Math.max(1, box.width - 10 - right) / Math.max(bars.length, 20);
    const index = Math.floor((event.clientX - box.left - 10) / step);
    model.hover = index >= 0 && index < bars.length ? index : -1; drawChart();
  });
  $('market-chart').addEventListener('mouseleave', () => { model.hover = -1; drawChart(); });
  const resizeObserver = new ResizeObserver(() => { drawChart(); drawSparkline(); drawDualChart(); });
  resizeObserver.observe($('chart-wrap')); resizeObserver.observe($('equity-sparkline')); resizeObserver.observe($('dual-chart'));
  document.addEventListener('visibilitychange', () => { if (!document.hidden) { drawChart(); updateClock(); } });
  setInterval(updateClock, 1000);
  bootstrap().catch(() => { /* State polling remains useful while bootstrap recovers. */ });
  updateClock(); drawChart(); poll();
})();
