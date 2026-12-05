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

  function bubbleHtml(role, text, time) {
    var isUser = role === 'user';
    return '<div class="chat-avatar">' + (isUser ? '我' : 'm') + '</div>' +
      '<div class="chat-bubble"><div class="chat-meta">' +
      (isUser ? '我' : 'moa-gateway') + ' · ' + esc(time || fmtTime(Date.now())) +
      '</div>' + (isUser ? '<pre class="chat-text">' + esc(text) + '</pre>' : renderAssistantHtml(text)) +
      '</div>';
  }

  function addMessage(role, text, time) {
    var list = document.getElementById('chat-messages');
    if (!list) return;
    var isUser = role === 'user';
    var bubble = document.createElement('div');
    bubble.className = 'chat-row chat-' + (isUser ? 'user' : 'assistant');
    bubble.innerHTML = bubbleHtml(role, text, time);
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
      '<div class="chat-pending-text" role="status">正在处理…</div></div>';
    list.appendChild(bubble);
    list.scrollTop = list.scrollHeight;
    return bubble;
  }

  function replaceMessage(bubble, text) {
    if (!bubble || !bubble.parentNode) {
      addMessage('assistant', text);
      return;
    }
    bubble.className = 'chat-row chat-assistant';
    bubble.removeAttribute('aria-busy');
    bubble.innerHTML = bubbleHtml('assistant', text);
    var list = document.getElementById('chat-messages');
    if (list) list.scrollTop = list.scrollHeight;
  }

  function errorBubbleHtml(text) {
    return '<div class="chat-avatar">m</div>' +
      '<div class="chat-bubble chat-bubble-error"><div class="chat-meta">moa-gateway · ' +
      esc(fmtTime(Date.now())) + '</div>' +
      '<div class="chat-error" role="alert">' + esc(text) + '</div></div>';
  }

  function addErrorMessage(text) {
    var list = document.getElementById('chat-messages');
    if (!list) return;
    var bubble = document.createElement('div');
    bubble.className = 'chat-row chat-assistant';
    bubble.innerHTML = errorBubbleHtml(text);
    list.appendChild(bubble);
    list.scrollTop = list.scrollHeight;
  }

  function replaceMessageWithError(bubble, text) {
    if (!bubble || !bubble.parentNode) {
      addErrorMessage(text);
      return;
    }
    bubble.className = 'chat-row chat-assistant';
    bubble.removeAttribute('aria-busy');
    bubble.innerHTML = errorBubbleHtml(text);
    var list = document.getElementById('chat-messages');
    if (list) list.scrollTop = list.scrollHeight;
  }

  function renderHistory(history) {
    var list = document.getElementById('chat-messages');
    if (!list) return;
    list.innerHTML = '';
    if (!history || !history.length) {
      list.innerHTML = '<div class="empty-state">描述任务开始吧（例如：检查当前仓库的测试失败原因，给出可复核的修复方案）<br>输入后按 Enter 发送，处理过程可按需展开</div>';
      return;
    }
    history.forEach(function (item) {
      addMessage(item.role === 'user' ? 'user' : 'assistant', item.content);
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

  function sendMessage() {
    var input = document.getElementById('chat-input');
    var text = (input ? input.value : '').trim();
    if (!text || busy) return;
    input.value = '';
    addMessage('user', text);
    busy = true;
    var sendBtn = document.getElementById('chat-send-btn');
    if (sendBtn) {
      sendBtn.disabled = true;
      sendBtn.textContent = '处理中…';
    }
    var pending = addPendingMessage();
      fetch('/dashboard/api/chat', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ session_id: sessionId, text: text, user_id: userId })
    }).then(function (res) {
      return res.json().catch(function () {
        if (!res.ok) return {};
        throw new Error('响应格式异常');
      }).then(function (data) {
        return { res: res, data: data };
      });
    }).then(function (result) {
      if (!result.res.ok) {
        replaceMessageWithError(pending, result.data.message || result.data.error || ('请求失败: ' + result.res.status));
        return;
      }
      replaceMessage(pending, result.data.text || '（空回复）');
    }).catch(function (err) {
      replaceMessageWithError(pending, '请求失败: ' + err.message);
    }).finally(function () {
      busy = false;
      if (sendBtn) {
        sendBtn.disabled = false;
        sendBtn.textContent = '发送';
      }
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
