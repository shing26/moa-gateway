/* moa-gateway · 任务对话界面（展示层） */
(function () {
  'use strict';

  var $ = function (sel, root) {
    return (root || document).querySelector(sel);
  };

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function fmtTime(ts) {
    var t = new Date(ts);
    if (Number.isNaN(t.getTime())) return '';
    function p(n) { return String(n).padStart(2, '0'); }
    return p(t.getHours()) + ':' + p(t.getMinutes()) + ':' + p(t.getSeconds());
  }

  var SESSION_KEY = 'moa-web-chat-sid';
  var sessionId = localStorage.getItem(SESSION_KEY) ||
    'web-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 8);
  localStorage.setItem(SESSION_KEY, sessionId);

  // 用户 ID 跨会话保持：重置会话换的是 session，长期记忆仍按同一个 user 归属。
  var USER_KEY = 'moa-web-chat-uid';
  var userId = localStorage.getItem(USER_KEY) || 'web-user';

  var busy = false;
  // 120 秒：web 对话可能跑多步 Agent（模型 + 工具），dashboard 测试台用的 25 秒
  // 会误伤正常长回合；120 秒覆盖常见长任务，同时把「busy 卡死」的等待上限限制在
  // 两分钟。abort 只停止前端等待，服务端可能仍在执行。
  var CHAT_TIMEOUT_MS = 120000;
  var activeController = null;
  var activeTimer = null;
  var stopReason = '';

  function sessionBadge() {
    var el = document.getElementById('chat-sid');
    if (el) el.textContent = sessionId;
    var uidEl = document.getElementById('chat-uid');
    if (uidEl) {
      uidEl.value = userId;
      uidEl.addEventListener('change', function () {
        userId = uidEl.value.trim() || 'web-user';
        localStorage.setItem(USER_KEY, userId);
      });
    }
  }

  // 处理过程属于按需信息：默认只给结论，点「查看处理过程」才展开原始步骤。
  function renderAssistantHtml(text) {
    var raw = String(text == null ? '' : text);
    var plan = raw.indexOf('\n**执行计划**');
    var steps = raw.indexOf('\n### 步骤');
    var cut = -1;
    [plan, steps].forEach(function (i) {
      if (i >= 0 && (cut < 0 || i < cut)) cut = i;
    });
    if (cut < 1) return '<pre class="chat-text">' + esc(raw) + '</pre>';
    var lead = raw.slice(0, cut).split('\n').map(function (line) {
      return esc(line.replace(/^#{1,6}\s*/, '').replace(/\*\*/g, ''));
    }).join('\n');
    var process = raw.slice(cut + 1).trim();
    return '<pre class="chat-text">' + lead + '</pre>' +
      '<details class="chat-process"><summary>查看处理过程</summary>' +
      '<pre class="chat-text">' + esc(process) + '</pre></details>';
  }

  // 来源面板（B14-WD 有出处的回答）：每条 source 可点回知识库详情页。
  // 动态文本一律经 esc() 转义；链接复用 dashboard.js 的 encodeURIComponent 姿势。
  function sourcesHtml(sources) {
    var items = Array.isArray(sources) ? sources : [];
    if (!items.length) return '';
    var rows = '';
    for (var i = 0; i < items.length; i++) {
      var s = items[i] || {};
      if (!s.doc_id) continue;
      var chunkShort = String(s.chunk_id || '').length > 28
        ? String(s.chunk_id).slice(0, 28) + '…' : String(s.chunk_id || '');
      var tone = s.verified ? 'ok' : 'warn';
      var label = s.verified ? '已验证' : '未验证';
      rows += '<li class="chat-source-item">' +
        '<a href="/dashboard/knowledge/' + encodeURIComponent(String(s.doc_id)) + '">' +
        esc(s.title || '(无标题)') + '</a>' +
        '<span class="chat-source-meta">' + esc(chunkShort) + '</span>' +
        (s.retrieved_at ? '<span class="chat-source-meta">' + esc(String(s.retrieved_at)) + '</span>' : '') +
        '<span class="chat-source-pill" data-tone="' + tone + '">' + label + '</span>' +
        '</li>';
    }
    if (!rows) return '';
    return '<div class="chat-sources" aria-label="回答来源"><div class="chat-sources-title">来源</div>' +
      '<ul class="chat-source-list">' + rows + '</ul></div>';
  }

  // 无锚点警示：检索跑过但没有可核对的出处时，服务端返回 status="unverified"
  // 与拒答文本；这里渲染显式「未验证」警示，不渲染引用列表，也不冒充出处。
  function unverifiedHtml() {
    return '<div class="chat-sources chat-sources-unverified" data-tone="warn" role="alert">' +
      '未找到可核对的出处，本次回答未经验证。</div>';
  }

  function bubbleHtml(role, text, time, sources, opts) {
    var isUser = role === 'user';
    var options = opts || {};
    var extra = '';
    if (isUser) {
      extra = '<pre class="chat-text">' + esc(text) + '</pre>';
    } else {
      extra = renderAssistantHtml(text) + sourcesHtml(sources);
      if (options.unverified) extra += unverifiedHtml();
    }
    return '<div class="chat-avatar">' + (isUser ? '我' : 'm') + '</div>' +
      '<div class="chat-bubble"><div class="chat-meta">' +
      (isUser ? '我' : 'moa-gateway') + ' · ' + esc(time || fmtTime(Date.now())) +
      '</div>' + extra +
      '</div>';
  }

  function addMessage(role, text, time, sources, opts) {
    var list = document.getElementById('chat-messages');
    if (!list) return;
    var isUser = role === 'user';
    var bubble = document.createElement('div');
    bubble.className = 'chat-row chat-' + (isUser ? 'user' : 'assistant');
    bubble.innerHTML = bubbleHtml(role, text, time, sources, opts);
    list.appendChild(bubble);
    list.scrollTop = list.scrollHeight;
    return bubble;
  }

  // 发送后先占位，成功/失败都复用同一个气泡，避免消息流出现重复 assistant 气泡。
  function addPendingMessage() {
    var list = document.getElementById('chat-messages');
    if (!list) return null;
    var bubble = document.createElement('div');
    bubble.className = 'chat-row chat-assistant chat-pending';
    bubble.setAttribute('aria-busy', 'true');
    bubble.innerHTML =
      '<div class="chat-avatar">m</div>' +
      '<div class="chat-bubble"><div class="chat-meta">moa-gateway · ' +
      esc(fmtTime(Date.now())) + '</div>' +
      '<div class="chat-pending-text" role="status">正在处理…</div>' +
      '<button class="btn btn-ghost btn-sm chat-stop-btn" type="button">停止等待</button></div>';
    var stopBtn = bubble.querySelector('.chat-stop-btn');
    if (stopBtn) {
      stopBtn.addEventListener('click', function () {
        if (stopBtn.disabled) return;
        stopBtn.disabled = true;
        requestStop();
      });
    }
    list.appendChild(bubble);
    list.scrollTop = list.scrollHeight;
    return bubble;
  }

  function replaceMessage(bubble, text, sources, opts) {
    if (!bubble || !bubble.parentNode) {
      addMessage('assistant', text, null, sources, opts);
      return;
    }
    bubble.className = 'chat-row chat-assistant';
    bubble.removeAttribute('aria-busy');
    bubble.innerHTML = bubbleHtml('assistant', text, null, sources, opts);
    var list = document.getElementById('chat-messages');
    if (list) list.scrollTop = list.scrollHeight;
  }

  // 失败气泡可选带「重试」：源文本随气泡闭包保存，点击后原样重发一次。
  function errorBubbleHtml(text, retryText) {
    var retry = retryText == null ? '' :
      '<button class="btn btn-ghost btn-sm chat-retry-btn chat-error-retry" type="button">重试</button>';
    return '<div class="chat-avatar">m</div>' +
      '<div class="chat-bubble chat-bubble-error"><div class="chat-meta">moa-gateway · ' +
      esc(fmtTime(Date.now())) + '</div>' +
      '<div class="chat-error" role="alert">' + esc(text) + '</div>' + retry + '</div>';
  }

  // 重试按钮只发一次：点击即标记 consumed 并禁用，请求在途期间所有重试按钮都禁用。
  function bindRetry(bubble, retryText) {
    if (retryText == null) return;
    var btn = bubble.querySelector('.chat-error-retry');
    if (!btn) return;
    btn.addEventListener('click', function () {
      if (btn.disabled) return;
      btn.setAttribute('data-consumed', '1');
      btn.disabled = true;
      sendMessage(retryText);
    });
  }

  function setRetryButtonsDisabled(disabled) {
    var list = document.getElementById('chat-messages');
    if (!list) return;
    var buttons = list.querySelectorAll('.chat-error-retry');
    for (var i = 0; i < buttons.length; i++) {
      if (buttons[i].getAttribute('data-consumed') === '1') continue;
      buttons[i].disabled = disabled;
    }
  }

  function addErrorMessage(text, retryText) {
    var list = document.getElementById('chat-messages');
    if (!list) return;
    var bubble = document.createElement('div');
    bubble.className = 'chat-row chat-assistant';
    bubble.innerHTML = errorBubbleHtml(text, retryText);
    list.appendChild(bubble);
    list.scrollTop = list.scrollHeight;
    bindRetry(bubble, retryText);
    return bubble;
  }

  function replaceMessageWithError(bubble, text, retryText) {
    if (!bubble || !bubble.parentNode) {
      addErrorMessage(text, retryText);
      return;
    }
    bubble.className = 'chat-row chat-assistant';
    bubble.removeAttribute('aria-busy');
    bubble.innerHTML = errorBubbleHtml(text, retryText);
    bindRetry(bubble, retryText);
    var list = document.getElementById('chat-messages');
    if (list) list.scrollTop = list.scrollHeight;
  }

  // 停止等待只代表不再等待：服务端可能仍在执行，不能按成功渲染。
  function replaceMessageWithStopped(bubble, text) {
    replaceMessageWithError(bubble, text);
  }

  function stopNotice() {
    if (stopReason === 'timeout') {
      return '请求超时（超过 120 秒），已停止等待；服务端可能仍在执行。';
    }
    return '已停止等待；服务端可能仍在执行。';
  }

  // 待审批输出：气泡内联「核准 / 驳回」。审批令牌与原子认领都在服务端决策
  // 端点里完成（重复点击 409），这里只负责禁用控件并把结果落回同一个气泡。
  // 令牌只随请求头发送：不进 localStorage/sessionStorage，也不写日志。
  function pendingReviewHtml(text) {
    return '<div class="chat-avatar">m</div>' +
      '<div class="chat-bubble"><div class="chat-meta">moa-gateway · ' +
      esc(fmtTime(Date.now())) + '</div>' +
      renderAssistantHtml(text) +
      '<div class="chat-approval" role="group" aria-label="待审批输出">' +
      '<p class="chat-approval-hint">该输出需要人工审批后才会生效。</p>' +
      '<input class="chat-approval-token" type="password" autocomplete="off" ' +
      'placeholder="审批令牌" aria-label="审批令牌">' +
      '<div class="chat-approval-actions">' +
      '<button class="btn btn-primary btn-sm chat-approve-btn" type="button">核准</button>' +
      '<button class="btn btn-ghost btn-sm chat-reject-btn" type="button">驳回</button>' +
      '</div>' +
      '<p class="chat-approval-notice" role="alert" hidden></p>' +
      '</div></div>';
  }

  function setApprovalBusy(bubble, isBusy) {
    var controls = bubble.querySelectorAll('.chat-approval-actions button, .chat-approval-token');
    for (var i = 0; i < controls.length; i++) controls[i].disabled = isBusy;
  }

  function showApprovalNotice(bubble, message) {
    var notice = $('.chat-approval-notice', bubble);
    if (!notice) return;
    notice.textContent = message;
    notice.hidden = false;
  }

  function decideHitl(traceId, action, token) {
    return fetch('/dashboard/api/chat/hitl/decide', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'X-HITL-Approver-Token': token
      },
      body: JSON.stringify({
        session_id: sessionId,
        trace_id: traceId,
        action: action
      })
    }).then(function (res) {
      return res.json().catch(function () {
        if (!res.ok) return {};
        throw new Error('响应格式异常');
      }).then(function (data) {
        return { res: res, data: data };
      });
    });
  }

  function approvalErrorMessage(result) {
    if (result.res.status === 403) return '审批令牌无效';
    if (result.res.status === 503) return 'Web 审批未配置';
    if (result.res.status === 409) return '已失效或已被处理';
    return result.data.message || result.data.error || ('请求失败: ' + result.res.status);
  }

  function renderPendingReview(bubble, text, traceId) {
    var target = bubble && bubble.parentNode ? bubble : addMessage('assistant', text);
    if (!target) return;
    target.className = 'chat-row chat-assistant chat-awaiting-review';
    target.removeAttribute('aria-busy');
    target.innerHTML = pendingReviewHtml(text);
    var tokenInput = $('.chat-approval-token', target);
    function onDecide(action) {
      var token = tokenInput ? tokenInput.value.trim() : '';
      if (!token) {
        showApprovalNotice(target, '请输入审批令牌');
        if (tokenInput) tokenInput.focus();
        return;
      }
      setApprovalBusy(target, true);
      decideHitl(traceId, action, token).then(function (result) {
        if (result.res.ok) {
          if (tokenInput) tokenInput.value = '';
          replaceMessage(target, result.data.text || '（已处理）');
          return;
        }
        showApprovalNotice(target, approvalErrorMessage(result));
        // 409 = 记录已被处理：控件不能恢复；其余失败允许重试。
        if (result.res.status !== 409) setApprovalBusy(target, false);
      }).catch(function (err) {
        showApprovalNotice(target, '请求失败: ' + err.message);
        setApprovalBusy(target, false);
      });
    }
    var approveBtn = $('.chat-approve-btn', target);
    var rejectBtn = $('.chat-reject-btn', target);
    if (approveBtn) approveBtn.addEventListener('click', function () { onDecide('approve'); });
    if (rejectBtn) rejectBtn.addEventListener('click', function () { onDecide('reject'); });
  }

  function renderHistory(history) {
    var list = document.getElementById('chat-messages');
    if (!list) return;
    list.innerHTML = '';
    if (!history || !history.length) {
      list.innerHTML = '<div class="empty-state">描述任务开始吧（例如：帮我检索关于报销流程的文档，并给出引用出处）<br>输入后按 Enter 发送，处理过程可按需展开</div>';
      return;
    }
    history.forEach(function (item) {
      // 挂起的轮次带着 pending_review + trace_id：刷新后用与实时消息相同的
      // 卡片结构重建审批卡（令牌输入 + 核准 / 驳回），而不是当成已通过的
      // 普通 assistant 气泡。审批完成后服务端会摘掉标记，这里自然回落普通渲染。
      if (item && item.pending_review === true) {
        var pendingBubble = addMessage('assistant', item.content);
        renderPendingReview(pendingBubble, item.content, item.trace_id || '');
        return;
      }
      // Q3 裁决 A：历史 assistant 条目带 sources，刷新后来源面板可重建；
      // resolve_pending 替换后的条目没有 sources，旧引用不再渲染。
      // 普通条目渲染保持既有调用形状；assistant 条目追加 sources 参数。
      if (item.role === 'user') {
        addMessage(item.role === 'user' ? 'user' : 'assistant', item.content);
      } else {
        addMessage('assistant', item.content, null, item.sources || [], null);
      }
    });
  }

  function renderHistoryError() {
    var list = document.getElementById('chat-messages');
    if (!list) return;
    list.innerHTML =
      '<div class="empty-state" data-tone="error" role="alert">' +
      '历史记录加载失败，请检查网络后重试。' +
      '<button class="btn btn-ghost btn-sm chat-retry-btn" id="chat-history-retry" type="button">重试</button>' +
      '</div>';
    var retry = document.getElementById('chat-history-retry');
    if (retry) retry.addEventListener('click', loadHistory);
  }

  function loadHistory() {
      fetch('/dashboard/api/chat/history', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId })
    }).then(function (res) {
      if (!res.ok) throw new Error('HTTP ' + res.status);
      return res.json();
    })
      .then(function (data) { renderHistory(data.history || []); })
      .catch(function () { renderHistoryError(); });
  }

  function setSendBusy(isBusy) {
    busy = isBusy;
    var sendBtn = document.getElementById('chat-send-btn');
    if (sendBtn) {
      sendBtn.disabled = isBusy;
      sendBtn.textContent = isBusy ? '处理中…' : '发送';
    }
  }

  // 失败回填：只有输入框为空（用户没开始写新内容）才回填原文，绝不覆盖草稿。
  function restoreDraft(text) {
    var input = document.getElementById('chat-input');
    if (input && !input.value.trim()) input.value = text;
  }

  // 超时或用户点「停止等待」都走这里：置位后 abort，catch 不再按失败/成功渲染。
  function requestStop() {
    if (!busy || stopReason) return;
    stopReason = 'stop';
    if (activeController) activeController.abort();
  }

  function sendMessage(retryText) {
    var input = document.getElementById('chat-input');
    var isRetry = typeof retryText === 'string' && retryText.length > 0;
    var text = isRetry ? retryText : (input ? input.value : '').trim();
    if (!text || busy) return;
    var draft = input ? input.value : '';
    // 重试时只有输入框为空或仍是原文才清空，用户新写的草稿保持原样。
    if (!isRetry || !draft.trim() || draft.trim() === text) {
      if (input) input.value = '';
    }
    if (!isRetry) addMessage('user', text);
    setSendBusy(true);
    setRetryButtonsDisabled(true);
    var pending = addPendingMessage();
    var controller = new AbortController();
    activeController = controller;
    stopReason = '';
    activeTimer = window.setTimeout(function () {
      if (stopReason) return;
      stopReason = 'timeout';
      controller.abort();
    }, CHAT_TIMEOUT_MS);
      fetch('/dashboard/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, text: text, user_id: userId }),
      signal: controller.signal
    }).then(function (res) {
      return res.json().catch(function () {
        if (!res.ok) return {};
        throw new Error('响应格式异常');
      }).then(function (data) {
        return { res: res, data: data };
      });
    }).then(function (result) {
      if (stopReason) {
        replaceMessageWithStopped(pending, stopNotice());
        return;
      }
      if (!result.res.ok) {
        restoreDraft(text);
        replaceMessageWithError(pending, result.data.message || result.data.error || ('请求失败: ' + result.res.status), text);
        return;
      }
      if (result.data.status === 'pending_review') {
        renderPendingReview(pending, result.data.text || '（待审批）', result.data.trace_id);
        return;
      }
      // 有出处的回答：status=unverified 时渲染「未验证」警示而非引用列表；
      // 正常回答带 sources 时在文本之后渲染来源面板。
      var unverified = result.data.status === 'unverified';
      var liveSources = unverified ? [] : (result.data.sources || []);
      replaceMessage(pending, result.data.text || '（空回复）', liveSources, { unverified: unverified });
    }).catch(function (err) {
      if (stopReason || (err && err.name === 'AbortError')) {
        replaceMessageWithStopped(pending, stopNotice());
        return;
      }
      restoreDraft(text);
      replaceMessageWithError(pending, '请求失败: ' + err.message, text);
    }).finally(function () {
      if (activeTimer) {
        window.clearTimeout(activeTimer);
        activeTimer = null;
      }
      activeController = null;
      stopReason = '';
      setSendBusy(false);
      setRetryButtonsDisabled(false);
      var inputEl = document.getElementById('chat-input');
      if (inputEl) inputEl.focus();
    });
  }

  function initChat() {
    sessionBadge();
    loadHistory();
    var form = document.getElementById('chat-form');
    if (form) form.addEventListener('submit', function (e) {
      e.preventDefault();
      sendMessage();
    });
    var sendBtn = document.getElementById('chat-send-btn');
    if (sendBtn) sendBtn.addEventListener('click', sendMessage);
    var resetBtn = document.getElementById('chat-reset-btn');
    if (resetBtn) resetBtn.addEventListener('click', function () {
      sessionId = 'web-' + Date.now().toString(36) + '-' + Math.random().toString(36).slice(2, 8);
      localStorage.setItem(SESSION_KEY, sessionId);
      sessionBadge();
      loadHistory();
    });
    document.addEventListener('DOMContentLoaded', function () {
      var inputEl = document.getElementById('chat-input');
      if (inputEl) inputEl.focus();
    });
  }

  if (document.body && document.body.dataset.page === 'chat') {
    initChat();
  } else {
    document.addEventListener('DOMContentLoaded', function () {
      if (document.body.dataset.page === 'chat') initChat();
    });
  }
})();
