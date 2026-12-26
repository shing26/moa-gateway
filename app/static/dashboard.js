/* Hallmark · dashboard interactions · bright SaaS console */
(function () {
  'use strict';

  var $ = function (sel, root) {
    return (root || document).querySelector(sel);
  };
  var $$ = function (sel, root) {
    return Array.prototype.slice.call((root || document).querySelectorAll(sel));
  };

  function esc(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }

  function fetchJSON(url, options) {
    return fetch(url, options).then(function (res) {
      if (!res.ok) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          var msg = data && (data.detail || data.error || data.message);
          var label = '请求失败: ' + res.status;
          throw new Error(msg ? label + ' - ' + msg : label);
        });
      }
      return res.json();
    });
  }

  function setStat(id, value) {
    var el = document.getElementById(id);
    if (el) el.textContent = String(value);
  }

  var toastTimer = null;
  function toast(message, tone) {
    var el = document.getElementById('toast');
    if (!el) return;
    el.textContent = message;
    el.dataset.tone = tone || 'success';
    el.classList.add('show');
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(function () {
      el.classList.remove('show');
    }, 2400);
  }

  function setLoading(btn, loading) {
    if (!btn) return;
    if (loading) {
      btn.dataset.originalText = btn.textContent.trim();
      btn.textContent = btn.dataset.loadingText || '处理中…';
      btn.disabled = true;
      btn.classList.add('is-loading');
    } else {
      btn.textContent = btn.dataset.originalText || btn.textContent;
      btn.disabled = false;
      btn.classList.remove('is-loading');
    }
  }

  // 空/加载/错误三态共用容器，但用 data-tone 区分语义：
  // loading 中性、empty 弱化、error 使用 danger 语义色并带 role="alert"。
  function emptyState(text, tone) {
    var kind = tone || 'empty';
    var a11y = kind === 'error' ? ' role="alert"'
      : kind === 'loading' ? ' aria-busy="true"' : '';
    return '<div class="empty-state" data-tone="' + kind + '"' + a11y + '>' +
      esc(text) + '</div>';
  }

  // 表格三态行：colspan 由调用处按表头列数显式给出（logs 8 / sessions-docs 4 / flags 3），
  // 错误行带 role="alert"，加载行标记 aria-busy。
  function rowState(tone, text, cols) {
    var a11y = tone === 'error' ? ' role="alert"'
      : tone === 'loading' ? ' aria-busy="true"' : '';
    return '<tr class="row-state" data-tone="' + tone + '">' +
      '<td colspan="' + cols + '" class="row-state-cell"' + a11y + '>' +
      esc(text) + '</td></tr>';
  }

  function badge(value, tone) {
    return '<span class="badge badge-' + (tone || 'neutral') + '">' + esc(value) + '</span>';
  }

  function fmtTime(ts) {
    if (!ts) return '—';
    var t = new Date(ts);
    if (Number.isNaN(t.getTime())) return String(ts).slice(0, 19).replace('T', ' ');
    function p(n) {
      return String(n).padStart(2, '0');
    }
    return t.getFullYear() + '-' + p(t.getMonth() + 1) + '-' + p(t.getDate()) + ' ' +
      p(t.getHours()) + ':' + p(t.getMinutes()) + ':' + p(t.getSeconds());
  }

  function redisLabel(value) {
    if (!value) return '未知';
    var s = String(value);
    if (s.indexOf('connected') !== -1) return '已连接';
    if (s.indexOf('fallback') !== -1) return '内存回退';
    if (s.indexOf('error') !== -1) return '异常';
    return s;
  }

  function statusTone(value) {
    var s = String(value);
    if (s.indexOf('error') !== -1) return 'danger';
    if (s.indexOf('fallback') !== -1) return 'warn';
    return 'success';
  }

  function initHealthChip() {
    var chip = document.getElementById('health-chip');
    if (!chip) return;
    fetchJSON('/healthz').then(function (health) {
      var ok = health.status === 'healthy';
      chip.textContent = ok ? '系统健康' : '系统降级';
      chip.dataset.tone = ok ? 'success' : 'warn';
    }).catch(function () {
      chip.textContent = '服务离线';
      chip.dataset.tone = 'danger';
    });
  }

  var overviewBusy = false;
  var overviewInterval = 5000;

  function initOverview() {
    refreshOverview();
    window.setTimeout(overviewTick, overviewInterval);
  }

  function overviewTick() {
    if (overviewBusy) return;
    refreshOverview();
    window.setTimeout(overviewTick, overviewInterval);
  }

  function refreshOverview() {
    if (overviewBusy) return;
    overviewBusy = true;
    Promise.all([
      fetchJSON('/healthz'),
      fetchJSON('/dashboard/api/sessions'),
      fetchJSON('/knowledge/list'),
      fetchJSON('/dashboard/api/logs')
    ]).then(function (results) {
      overviewInterval = 5000;
      var health = results[0];
      var sessions = results[1];
      var kb = results[2];
      var logs = results[3];
      var ok = health.status === 'healthy';
      setStat('stat-health', ok ? '健康' : '降级');
      setStat('stat-redis', redisLabel(health.checks && health.checks.redis));
      setStat('stat-sessions', (sessions.sessions || []).length);
      setStat('stat-docs', kb.total || 0);

      var checks = health.checks || {};
      var detail = document.getElementById('health-detail');
      var keys = Object.keys(checks);
      detail.innerHTML = keys.length
        ? keys.map(function (key) {
            return '<div class="check-item">' +
              '<span class="status-dot status-' + statusTone(checks[key]) + '"></span>' +
              '<span class="check-label">' + esc(key) + '</span>' +
              '<span class="check-value mono">' + esc(String(checks[key])) + '</span></div>';
          }).join('')
        : emptyState('暂无检查项');

      renderRecentLogs((logs.logs || []).slice(0, 5));
    }).catch(function (err) {
      overviewInterval = Math.min(overviewInterval * 2, 30000);
      var detail = document.getElementById('health-detail');
      if (detail) detail.innerHTML = emptyState(err.message, 'error');
    }).finally(function () {
      overviewBusy = false;
    });
  }

  function renderRecentLogs(logs) {
    var box = document.getElementById('recent-logs');
    if (!box) return;
    if (!logs.length) {
      box.innerHTML = emptyState('暂无请求日志');
      return;
    }
    box.innerHTML = '<div class="mini-log">' + logs.map(function (entry) {
      return '<div class="mini-log-row">' +
        '<span class="mono mini-time">' + esc(fmtTime(entry.timestamp)) + '</span>' +
        badge(entry.intent || 'unknown', 'accent') +
        '<span class="mini-agent">' + esc(entry.agent_name || '—') + '</span>' +
        '<span class="mini-input">' + esc((entry.input_preview || '').slice(0, 60)) + '</span>' +
        '</div>';
    }).join('') + '</div>';
  }

  function initKnowledge() {
    var pending = sessionStorage.getItem('moaToast');
    if (pending) {
      sessionStorage.removeItem('moaToast');
      toast(pending);
    }
    var upload = document.getElementById('kb-upload');
    if (upload) upload.addEventListener('submit', onUpload);
    var fileBtn = document.getElementById('kb-file-btn');
    if (fileBtn) fileBtn.addEventListener('click', onUploadFile);
    var searchForm = document.getElementById('kb-search-form');
    if (searchForm) searchForm.addEventListener('submit', onKbSearch);
    loadKb();
  }

  function onUpload(event) {
    event.preventDefault();
    var btn = document.getElementById('kb-upload-btn');
    var title = document.getElementById('kb-title').value.trim();
    var content = document.getElementById('kb-content').value.trim();
    if (!title || !content) return;
    setLoading(btn, true);
    fetchJSON('/dashboard/upload', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: title, content: content })
    }).then(function () {
      toast('已上传：' + title);
      document.getElementById('kb-title').value = '';
      document.getElementById('kb-content').value = '';
      loadKb();
    }).catch(function (err) {
      toast(err.message, 'danger');
    }).finally(function () {
      setLoading(btn, false);
    });
  }

  function onUploadFile() {
    var input = document.getElementById('kb-file');
    var btn = document.getElementById('kb-file-btn');
    var file = input && input.files && input.files[0];
    if (!file) {
      toast('请先选择文件', 'warn');
      return;
    }
    setLoading(btn, true);
    var formData = new FormData();
    formData.append('file', file);
    fetchJSON('/dashboard/api/knowledge/upload_file', {
      method: 'POST',
      body: formData
    }).then(function (data) {
      toast('已上传：' + (data.title || file.name));
      input.value = '';
      loadKb();
    }).catch(function (err) {
      toast(err.message, 'danger');
    }).finally(function () {
      setLoading(btn, false);
    });
  }

  function onKbSearch(event) {
    event.preventDefault();
    var btn = document.getElementById('kb-search-btn');
    var query = document.getElementById('kb-search-query').value.trim();
    if (!query) return;
    setLoading(btn, true);
    fetchJSON('/dashboard/api/knowledge/search', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query: query, top_k: 5 })
    }).then(function (data) {
      renderSearchResults(data);
    }).catch(function (err) {
      toast(err.message, 'danger');
    }).finally(function () {
      setLoading(btn, false);
    });
  }

  function renderSearchResults(data) {
    var box = document.getElementById('kb-search-results');
    var count = document.getElementById('kb-search-count');
    if (!box) return;
    var hits = data.hits || [];
    if (count) count.textContent = hits.length ? '命中 ' + hits.length + ' 个分块' : '';
    if (!hits.length) {
      box.innerHTML = emptyState('未命中任何分块，换个关键词试试');
      return;
    }
    box.innerHTML = '<div class="hit-list">' + hits.map(function (hit) {
      return '<div class="hit-item">' +
        '<span class="badge badge-accent">#' + hit.index + '</span>' +
        '<span class="hit-text">' + esc(hit.chunk) + '</span></div>';
    }).join('') + '</div>';
  }

  function loadKb() {
    var body = document.getElementById('kb-body');
    var count = document.getElementById('kb-count');
    if (!body) return;
    body.innerHTML = rowState('loading', '加载中…', 4);
    fetchJSON('/knowledge/list').then(function (data) {
      var docs = data.documents || [];
      if (count) count.textContent = '共 ' + docs.length + ' 篇';
      if (!docs.length) {
        body.innerHTML = rowState('empty', '暂无文档，先上传一篇', 4);
        return;
      }
      body.innerHTML = docs.map(function (doc) {
        return '<tr>' +
          '<td><strong>' + esc(doc.title) + '</strong></td>' +
          '<td class="mono">' + esc(String(doc.id).slice(0, 12)) + '</td>' +
          '<td>' + esc(doc.chunks) + ' 块</td>' +
          '<td class="col-actions">' +
          '<a class="btn btn-ghost btn-xs" href="/dashboard/knowledge/' + encodeURIComponent(doc.id) + '">查看</a> ' +
          '<button class="btn btn-danger btn-xs" type="button" data-id="' + esc(doc.id) + '">删除</button></td>' +
          '</tr>';
      }).join('');
      $$('[data-id]', body).forEach(function (btn) {
        btn.addEventListener('click', function () {
          onDeleteDoc(btn);
        });
      });
    }).catch(function (err) {
      body.innerHTML = rowState('error', err.message, 4);
    });
  }

  function onDeleteDoc(btn) {
    btn.disabled = true;
    fetchJSON('/dashboard/delete', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ doc_id: btn.dataset.id })
    }).then(function (data) {
      // 删除接口对不存在的文档返回 200 + {"ok": false}：必须读 ok，
      // 否则会把没删掉误报成成功。
      if (!data || data.ok !== true) {
        btn.disabled = false;
        toast('文档不存在或已被删除', 'danger');
        loadKb();
        return;
      }
      toast('已删除文档');
      loadKb();
    }).catch(function (err) {
      btn.disabled = false;
      toast(err.message, 'danger');
    });
  }

  function initKnowledgeDetail() {
    var root = document.getElementById('doc-detail-root');
    if (!root) return;
    loadDocDetail(root.dataset.docId);
  }

  function loadDocDetail(id) {
    var box = document.getElementById('doc-detail-root');
    if (!box) return;
    box.innerHTML = emptyState('加载中…', 'loading');
    fetchJSON('/dashboard/api/knowledge/' + encodeURIComponent(id)).then(function (data) {
      var doc = data.doc || {};
      var chunks = doc.chunks || [];
      box.innerHTML =
        '<div class="doc-head"><h3>' + esc(doc.title) + '</h3>' +
        '<span class="muted">' + chunks.length + ' 个分块</span></div>' +
        '<div class="doc-meta mono">' + esc(doc.id) + '</div>' +
        '<div class="doc-content"><strong>全文</strong><p>' + esc(doc.content) + '</p></div>' +
        '<div class="doc-chunks"><strong>分块</strong>' +
        chunks.map(function (chunk, i) {
          return '<div class="chunk-item"><span class="badge badge-neutral">#' + (i + 1) + '</span>' +
            '<span class="chunk-text">' + esc(chunk) + '</span></div>';
        }).join('') + '</div>' +
        '<div class="form-row doc-actions">' +
        '<button id="doc-delete-btn" class="btn btn-danger" type="button">删除文档</button></div>';
      var del = document.getElementById('doc-delete-btn');
      if (del) {
        del.addEventListener('click', function () {
          del.disabled = true;
          fetchJSON('/dashboard/delete', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ doc_id: id })
          }).then(function (data) {
            // 同 onDeleteDoc：ok 不为 true 表示目标文档不存在，
            // 留在当前页如实提示，不跳转、不清空详情。
            if (!data || data.ok !== true) {
              del.disabled = false;
              toast('文档不存在或已被删除', 'danger');
              loadKb();
              return;
            }
            sessionStorage.setItem('moaToast', '已删除文档');
            window.location.href = '/dashboard/knowledge';
          }).catch(function (err) {
            del.disabled = false;
            toast(err.message, 'danger');
          });
        });
      }
    }).catch(function (err) {
      box.innerHTML = emptyState(err.message, 'error');
    });
  }

  function initSessions() {
    loadSessions();
  }

  function loadSessions() {
    var body = document.getElementById('session-body');
    var count = document.getElementById('session-count');
    if (!body) return;
    body.innerHTML = rowState('loading', '加载中…', 4);
    fetchJSON('/dashboard/api/sessions').then(function (data) {
      var sessions = data.sessions || [];
      if (count) count.textContent = '共 ' + sessions.length + ' 个';
      if (!sessions.length) {
        body.innerHTML = rowState('empty', '暂无活跃会话', 4);
        return;
      }
      body.innerHTML = sessions.map(function (s) {
        var preview = (s.history || []).slice(-2).map(function (h) {
          var pending = h.pending_review === true ? badge('待审批', 'warn') : '';
          return '<div class="msg-row">' +
            '<span class="msg-role msg-role-' + esc(h.role) + '">' + esc(h.role) + '</span>' +
            '<span class="msg-text">' + esc(h.content) + '</span>' + pending + '</div>';
        }).join('') || '<div class="msg-row muted">无对话记录</div>';
        return '<tr>' +
          '<td class="session-id"><details class="id-fold"><summary>会话 ID</summary><span class="mono">' + esc(s.session_id) + '</span></details></td>' +
          '<td>' + badge(s.mode_label || s.mode || 'default', 'accent') + '</td>' +
          '<td class="preview-cell">' + preview + '</td>' +
          '<td class="col-actions">' +
          '<a class="btn btn-ghost btn-xs" href="/dashboard/sessions/' + encodeURIComponent(s.id) + '">详情</a> ' +
          '<button class="btn btn-ghost btn-xs" type="button" data-id="' + esc(s.id) + '">清空</button></td>' +
          '</tr>';
      }).join('');
      $$('[data-id]', body).forEach(function (btn) {
        btn.addEventListener('click', function () {
          onClearSession(btn);
        });
      });
    }).catch(function (err) {
      body.innerHTML = rowState('error', err.message, 4);
    });
  }

  function onClearSession(btn) {
    var id = btn.dataset.id;
    btn.disabled = true;
    fetchJSON('/dashboard/api/sessions/' + encodeURIComponent(id) + '/clear', {
      method: 'POST'
    }).then(function () {
      toast('会话已清空');
      loadSessions();
    }).catch(function (err) {
      btn.disabled = false;
      toast(err.message, 'danger');
    });
  }

  function initSessionDetail() {
    var root = document.getElementById('session-detail-root');
    if (!root) return;
    var sid = root.dataset.sid;
    loadSessionDetail(sid);
    var modeBtn = document.getElementById('session-mode-btn');
    if (modeBtn) {
      modeBtn.addEventListener('click', function () {
        onSessionMode(sid);
      });
    }
    var clearBtn = document.getElementById('session-clear-btn');
    if (clearBtn) {
      clearBtn.addEventListener('click', function () {
        onSessionClearDetail(sid);
      });
    }
  }

  function loadSessionDetail(sid) {
    var box = document.getElementById('session-history');
    var count = document.getElementById('session-history-count');
    if (!box) return;
    box.innerHTML = emptyState('加载中…', 'loading');
    fetchJSON('/dashboard/api/sessions/' + encodeURIComponent(sid)).then(function (data) {
      var select = document.getElementById('session-mode-select');
      if (select) select.value = data.mode || 'default';
      if (count) count.textContent = data.history.length + ' 条消息';
      if (!data.history.length) {
        box.innerHTML = emptyState('暂无对话记录', 'empty');
        return;
      }
      box.innerHTML = '<div class="history-list">' + data.history.map(function (h) {
        var pending = h.pending_review === true ? badge('待审批草稿（未交付）', 'warn') : '';
        return '<div class="history-item history-' + esc(h.role) + '">' +
          '<span class="history-role">' + esc(h.role) + '</span>' +
          '<div class="history-bubble">' + esc(h.content) + '</div>' + pending + '</div>';
      }).join('') + '</div>';
    }).catch(function (err) {
      box.innerHTML = emptyState(err.message, 'error');
    });
  }

  function onSessionMode(sid) {
    var select = document.getElementById('session-mode-select');
    var btn = document.getElementById('session-mode-btn');
    if (!select || !btn) return;
    setLoading(btn, true);
    fetchJSON('/dashboard/api/sessions/' + encodeURIComponent(sid) + '/mode', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ mode: select.value })
    }).then(function (data) {
      toast('模式已切换：' + data.mode_label);
      loadSessionDetail(sid);
    }).catch(function (err) {
      toast(err.message, 'danger');
    }).finally(function () {
      setLoading(btn, false);
    });
  }

  function onSessionClearDetail(sid) {
    var btn = document.getElementById('session-clear-btn');
    if (!btn) return;
    setLoading(btn, true);
    fetchJSON('/dashboard/api/sessions/' + encodeURIComponent(sid) + '/clear', {
      method: 'POST'
    }).then(function () {
      toast('会话已清空');
      loadSessionDetail(sid);
    }).catch(function (err) {
      toast(err.message, 'danger');
    }).finally(function () {
      setLoading(btn, false);
    });
  }

  function initTest() {
    var form = document.getElementById('webhook-form');
    if (form) form.addEventListener('submit', onTestSubmit);
  }

  function onTestSubmit(event) {
    event.preventDefault();
    var btn = document.getElementById('wh-send-btn');
    var text = document.getElementById('wh-text').value.trim();
    var payload = {
      session_id: document.getElementById('wh-session').value.trim() || 'dash-test',
      user_id: document.getElementById('wh-user').value.trim() || 'admin',
      text: text,
      message_id: 'dash-' + Date.now()
    };
    var box = document.getElementById('wh-result');
    box.hidden = false;
    document.getElementById('wh-status').textContent = '发送中…';
    document.getElementById('wh-body').textContent = '';
    setLoading(btn, true);
    var controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
    var timeoutId = null;
    if (controller) {
      timeoutId = window.setTimeout(function () {
        controller.abort();
        document.getElementById('wh-status').textContent = '请求超时（超过 25 秒）';
        box.querySelector('.status-dot').className = 'status-dot status-danger';
        document.getElementById('wh-body').textContent = '服务端响应超时，请检查模型配置或稍后重试';
      }, 25000);
    }
    // 经服务端代理转发，浏览器不再直连 /webhook：webhook token 只保存在服务端，
    // 测试台在常规鉴权配置（DASHBOARD_PASSWORD 已设置、GATEWAY_ALLOW_INSECURE=0）
    // 下也能拿到真实的上游 status/body，而不是必然 401。
    fetch('/dashboard/api/test/webhook', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ channel: 'feishu', payload: payload }),
      signal: controller ? controller.signal : undefined
    }).then(function (res) {
      return res.text().then(function (raw) {
        return { res: res, raw: raw };
      });
    }).then(function (result) {
      document.getElementById('wh-status').textContent =
        result.res.status + ' ' + result.res.statusText;
      var dot = box.querySelector('.status-dot');
      dot.className = 'status-dot status-' + (result.res.ok ? 'success' : 'danger');
      var pretty = result.raw;
      try {
        pretty = JSON.stringify(JSON.parse(result.raw), null, 2);
      } catch (e) {
        /* keep raw text */
      }
      document.getElementById('wh-body').textContent = pretty;
    }).catch(function (err) {
      if (err && err.name === 'AbortError') return;
      document.getElementById('wh-status').textContent = '请求失败';
      document.getElementById('wh-body').textContent = err.message;
    }).finally(function () {
      window.clearTimeout(timeoutId);
      setLoading(btn, false);
    });
  }

  // 请求日志：首载显示「加载中…」，之后每 3s 轮询只换数据不清表体。
  // 展开的原始记录按稳定行 key 记录在 expandedLogKeys 里，重绘（轮询或筛选）
  // 后按 key 恢复——筛选只影响渲染，不写 key 表，所以清空筛选后原展开行回来。
  var allLogs = [];
  var visibleLogs = [];
  var logsLoaded = false;
  var logsLoadingShown = false;
  var logsTimer = null;
  var expandedLogKeys = Object.create(null);

  // 稳定行 key：同一请求的 timestamp/session/intent 不随刷新变化；trace_id
  // 在时一并纳入，避免同秒同会话同意图的两条记录共用一个展开状态。
  function logKey(entry) {
    return [entry.timestamp, entry.session_id, entry.intent, entry.trace_id].map(function (value) {
      return String(value == null ? '' : value);
    }).join('\u001f');
  }

  function initLogs() {
    var filter = document.getElementById('log-filter');
    if (filter) filter.addEventListener('input', renderLogs);
    loadLogs();
    document.addEventListener('visibilitychange', onLogsVisibility);
    if (document.hidden) stopLogsPolling();
    else startLogsPolling();
  }

  // 只保留一个 interval：重复调用是空操作，可见性切换不会叠加计时器。
  function startLogsPolling() {
    if (logsTimer !== null) return;
    logsTimer = window.setInterval(function () {
      if (document.hidden) return;
      if (!window.__moaLogsLoading) loadLogs();
    }, 3000);
  }

  function stopLogsPolling() {
    if (logsTimer === null) return;
    window.clearInterval(logsTimer);
    logsTimer = null;
  }

  function onLogsVisibility() {
    if (document.hidden) {
      stopLogsPolling();
      return;
    }
    // 恢复时先保证只有一个 interval，再立即拉一次，不等下一个 3s。
    startLogsPolling();
    loadLogs();
  }

  function loadLogs() {
    var body = document.getElementById('log-body');
    if (!body) return;
    window.__moaLogsLoading = true;
    // 加载态只出现一次：后台轮询不清空表体，不重画「加载中…」。
    if (!logsLoadingShown) {
      logsLoadingShown = true;
      body.innerHTML = rowState('loading', '加载中…', 8);
    }
    fetchJSON('/dashboard/api/logs').then(function (data) {
      allLogs = data.logs || [];
      logsLoaded = true;
      clearLogsError();
      renderLogs();
    }).catch(function (err) {
      // 已有数据时保留当前表与展开状态，只给非阻塞提示，不清表、不收起。
      if (logsLoaded) {
        showLogsError('日志刷新失败：' + err.message);
        return;
      }
      body.innerHTML = rowState('error', err.message, 8);
    }).finally(function () {
      window.__moaLogsLoading = false;
    });
  }

  // 错误提示挂在表格之后，role="status" 让它非阻塞播报，不抢焦点、不遮挡表格。
  function logsErrorBox() {
    var box = document.getElementById('log-error');
    if (box) return box;
    var body = document.getElementById('log-body');
    var table = body ? body.closest('table') : null;
    var wrap = table ? table.parentNode : null;
    if (!wrap || !wrap.parentNode) return null;
    box = document.createElement('p');
    box.id = 'log-error';
    box.className = 'empty-state';
    box.dataset.tone = 'error';
    box.setAttribute('role', 'status');
    box.hidden = true;
    // 放在表格外框之后，不挤进带边框的 .table-wrap 里。
    wrap.parentNode.insertBefore(box, wrap.nextSibling);
    return box;
  }

  function showLogsError(message) {
    var box = logsErrorBox();
    if (!box) return;
    box.textContent = message;
    box.hidden = false;
  }

  function clearLogsError() {
    var box = document.getElementById('log-error');
    if (box) box.hidden = true;
  }

  function logDetailRow(entry) {
    return '<tr class="log-detail"><td colspan="8"><pre class="log-json">' +
      esc(JSON.stringify(entry, null, 2)) + '</pre></td></tr>';
  }

  function renderLogs() {
    var body = document.getElementById('log-body');
    var count = document.getElementById('log-count');
    var empty = document.getElementById('log-empty');
    if (!body) return;
    var filterEl = document.getElementById('log-filter');
    var q = (filterEl ? filterEl.value : '').trim().toLowerCase();
    var logs = allLogs.filter(function (entry) {
      if (!q) return true;
      return JSON.stringify(entry).toLowerCase().indexOf(q) !== -1;
    });
    visibleLogs = logs;
    if (count) count.textContent = allLogs.length ? '显示 ' + logs.length + ' / ' + allLogs.length : '暂无记录';
    if (!logs.length) {
      body.innerHTML = '';
      if (empty) empty.hidden = false;
      return;
    }
    if (empty) empty.hidden = true;
    // 展开状态只查 expandedLogKeys：新出现的行 key 不在表里，不会被误展开；
    // 筛掉的行 key 仍在表里，清空筛选后按原 key 恢复。
    body.innerHTML = logs.map(function (entry, index) {
      var key = logKey(entry);
      return '<tr>' +
        '<td class="mono">' + esc(fmtTime(entry.timestamp)) + '</td>' +
        '<td>' + badge(entry.intent || 'unknown', 'accent') + '</td>' +
        '<td>' + esc(entry.agent_name || '—') + '</td>' +
        '<td class="mono">' + esc(String(entry.session_id || '—').slice(0, 16)) + '</td>' +
        '<td class="mono">' + esc(entry.eval_score) + '</td>' +
        '<td class="mono log-preview" title="' + esc((entry.input_preview || '').slice(0, 200)) + '">' +
          esc((entry.input_preview || '').slice(0, 40)) + '</td>' +
        '<td class="mono log-preview" title="' + esc((entry.output_preview || '').slice(0, 200)) + '">' +
          esc((entry.output_preview || '').slice(0, 40)) + '</td>' +
        '<td class="col-actions"><button class="btn btn-ghost btn-xs" type="button" data-log-index="' +
        index + '">' + (expandedLogKeys[key] ? '收起原始记录' : '查看原始记录') + '</button></td>' +
        '</tr>' +
        (expandedLogKeys[key] ? logDetailRow(entry) : '');
    }).join('');
    $$('[data-log-index]', body).forEach(function (btn) {
      btn.addEventListener('click', function () {
        toggleLogDetail(btn);
      });
    });
  }

  // 只改状态再按当前数据重绘：展开内容随轮询更新，筛选不会清掉展开记录。
  function toggleLogDetail(btn) {
    var entry = visibleLogs[Number(btn.dataset.logIndex)];
    if (!entry) return;
    var key = logKey(entry);
    if (expandedLogKeys[key]) delete expandedLogKeys[key];
    else expandedLogKeys[key] = true;
    renderLogs();
  }

  function initOps() {
    var flagBody = document.getElementById('ops-flag-body');
    if (flagBody) flagBody.innerHTML = rowState('loading', '加载中…', 3);
    loadOpsConfig();
    var form = document.getElementById('ops-config-form');
    if (form) form.addEventListener('submit', onOpsSave);
    var testBtn = document.getElementById('ops-test-btn');
    if (testBtn) testBtn.addEventListener('click', onOpsTest);
    var syncBtn = document.getElementById('obsidian-sync-btn');
    if (syncBtn) syncBtn.addEventListener('click', onObsidianSync);
  }

  function loadOpsConfig() {
    fetchJSON('/dashboard/api/ops/config').then(function (data) {
      var provider = document.getElementById('ops-provider');
      var model = document.getElementById('ops-model');
      var baseUrl = document.getElementById('ops-base-url');
      if (provider) provider.value = data.llm.provider || 'direct';
      if (model) model.value = data.llm.model || '';
      if (baseUrl) baseUrl.value = data.llm.base_url || '';
      var keyStatus = document.getElementById('ops-key-status');
      if (keyStatus) {
        keyStatus.textContent = data.llm.api_key_set ? '当前已配置 API Key' : '当前未配置 API Key';
      }
      return fetchJSON('/healthz').then(function (health) {
        renderOpsStatus(data, health);
        renderFlags(data.flags || []);
      });
    }).catch(function (err) {
      var status = document.getElementById('ops-status');
      if (status) status.innerHTML = emptyState(err.message, 'error');
      var flagBody = document.getElementById('ops-flag-body');
      if (flagBody) flagBody.innerHTML = rowState('error', err.message, 3);
    });
  }

  function renderOpsStatus(data, health) {
    var box = document.getElementById('ops-status');
    if (!box) return;
    var obs = data.obsidian || {};
    var obsStatusEl = document.getElementById('ops-obsidian-status');
    if (obsStatusEl) {
      obsStatusEl.textContent = obs.enabled
        ? 'Vault: ' + (obs.root || '') + ' · ' + (obs.docs || 0) + ' 篇'
        : 'Obsidian 未启用';
    }
    var checks = health && health.checks || {};
    var redisTone = String(checks.redis || '').indexOf('error') !== -1 ? 'danger'
      : String(checks.redis || '').indexOf('fallback') !== -1 ? 'warn'
      : checks.redis ? 'success' : 'neutral';
    var items = [
      {
        label: 'Redis',
        value: checks.redis || (data.redis && data.redis.url ? data.redis.url : '未知'),
        tone: redisTone
      },
      {
        label: '飞书卡片',
        value: data.feishu && data.feishu.configured ? '已配置' : '未配置',
        tone: data.feishu && data.feishu.configured ? 'success' : 'neutral'
      },
      {
        label: 'OTel 端点',
        value: (data.tracing && data.tracing.otlp_endpoint) || '未设置',
        tone: (data.tracing && data.tracing.otlp_endpoint) ? 'success' : 'neutral'
      },
      {
        label: '全局限流',
        value: data.limiter && data.limiter.wired ? '已接入' : (data.limiter && data.limiter.note) || '未接入',
        tone: data.limiter && data.limiter.wired ? 'success' : 'neutral'
      },
      {
        label: 'Obsidian 同步',
        value: obs.enabled ? (obs.docs || 0) + ' 篇 · ' + ((obs.last_sync || '').slice(0, 19).replace('T', ' ') || '未同步') : '未启用',
        tone: obs.enabled ? 'success' : 'warn'
      }
    ];
    box.innerHTML = items.map(function (item) {
      return '<div class="check-item"><span class="status-dot status-' + item.tone + '"></span>' +
        '<span class="check-label">' + esc(item.label) + '</span>' +
        '<span class="check-value mono">' + esc(item.value) + '</span></div>';
    }).join('');
  }

  function onObsidianSync() {
    var btn = document.getElementById('obsidian-sync-btn');
    if (!btn) return;
    setLoading(btn, true);
    fetchJSON('/dashboard/api/ops/obsidian/sync', { method: 'POST' }).then(function (data) {
      if (data.enabled === false) {
        toast(data.message || 'Obsidian 未启用，未执行同步', 'warn');
      } else {
        toast('Obsidian 同步完成：' + data.changed + ' 篇变更');
      }
      loadOpsConfig();
    }).catch(function (err) {
      toast(err.message, 'danger');
    }).finally(function () {
      setLoading(btn, false);
    });
  }

  function renderFlags(flags) {
    var body = document.getElementById('ops-flag-body');
    if (!body) return;
    if (!flags.length) {
      body.innerHTML = rowState('empty', '暂无 Feature Flags', 3);
      return;
    }
    body.innerHTML = flags.map(function (flag) {
      var tone = flag.value === true ? 'success' : flag.value === false ? 'neutral' : 'accent';
      var toggle = typeof flag.value === 'boolean'
        ? '<button class="btn btn-ghost btn-xs" type="button" data-name="' + esc(flag.name) +
          '" data-value="' + flag.value + '">切换</button> '
        : '';
      return '<tr>' +
        '<td class="mono">' + esc(flag.name) + '</td>' +
        '<td>' + badge(String(flag.value), tone) + '</td>' +
        '<td class="col-actions">' + toggle +
        '<button class="btn btn-danger btn-xs" type="button" data-del="' + esc(flag.name) + '">还原</button></td>' +
        '</tr>';
    }).join('');
    $$('[data-name]', body).forEach(function (btn) {
      btn.addEventListener('click', function () {
        onFlagToggle(btn);
      });
    });
    $$('[data-del]', body).forEach(function (btn) {
      btn.addEventListener('click', function () {
        onFlagDelete(btn);
      });
    });
  }

  function onFlagToggle(btn) {
    var name = btn.dataset.name;
    var next = btn.dataset.value === 'true' ? false : true;
    btn.disabled = true;
    fetchJSON('/dashboard/api/ops/flags/' + encodeURIComponent(name), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ value: next })
    }).then(function () {
      toast('Flag 已更新：' + name);
      loadOpsConfig();
    }).catch(function (err) {
      btn.disabled = false;
      toast(err.message, 'danger');
    });
  }

  function onFlagDelete(btn) {
    var name = btn.dataset.del;
    btn.disabled = true;
    fetchJSON('/dashboard/api/ops/flags/' + encodeURIComponent(name), { method: 'DELETE' })
      .then(function () {
        toast('Flag 已还原：' + name);
        loadOpsConfig();
      })
      .catch(function (err) {
        btn.disabled = false;
        toast(err.message, 'danger');
      });
  }

  function onOpsSave(event) {
    event.preventDefault();
    var btn = document.getElementById('ops-save-btn');
    var body = {
      provider: document.getElementById('ops-provider').value || 'direct',
      model: document.getElementById('ops-model').value.trim(),
      base_url: document.getElementById('ops-base-url').value.trim(),
      api_key: document.getElementById('ops-api-key').value.trim() || null
    };
    setLoading(btn, true);
    fetchJSON('/dashboard/api/ops/config', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(function () {
      toast('配置已保存（运行时生效）');
      document.getElementById('ops-api-key').value = '';
      loadOpsConfig();
    }).catch(function (err) {
      // ADR-038：服务端默认关掉 ops 写入（DASHBOARD_OPS_WRITE 未显式置真值）时
      // 返回 403——裸的"请求失败: 403"没法告诉运维该动哪个开关，给出可读提示。
      var msg = String(err.message || '');
      if (msg.indexOf('403') !== -1 && msg.indexOf('ops_write_disabled') !== -1) {
        toast('保存被拒绝：服务端未开启 DASHBOARD_OPS_WRITE 开关（在服务运行环境显式设为 1 后即可保存）', 'danger');
      } else {
        toast(msg, 'danger');
      }
    }).finally(function () {
      setLoading(btn, false);
    });
  }

  function onOpsTest() {
    var btn = document.getElementById('ops-test-btn');
    var message = (document.getElementById('ops-test-message').value || '').trim() || 'ping';
    var body = {
      message: message,
      provider: document.getElementById('ops-provider').value || 'direct',
      model: document.getElementById('ops-model').value.trim() || null,
      base_url: document.getElementById('ops-base-url').value.trim() || null,
      api_key: document.getElementById('ops-api-key').value.trim() || null
    };
    var box = document.getElementById('ops-test-result');
    box.hidden = false;
    document.getElementById('ops-test-status').textContent = '测试中…';
    document.getElementById('ops-test-body').textContent = '';
    var dot = box.querySelector('.status-dot');
    dot.className = 'status-dot status-neutral';
    setLoading(btn, true);
    var progressTimer = window.setTimeout(function () {
      document.getElementById('ops-test-status').textContent = '仍在等待响应（正在尝试模型）';
    }, 5000);
    fetchJSON('/dashboard/api/ops/test', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    }).then(function (data) {
      var ok = !!data.ok;
      document.getElementById('ops-test-status').textContent = ok ? '连接成功' : '连接失败';
      dot.className = 'status-dot status-' + (ok ? 'success' : 'danger');
      document.getElementById('ops-test-body').textContent = ok ? data.reply : data.error;
    }).catch(function (err) {
      document.getElementById('ops-test-status').textContent = '请求失败';
      dot.className = 'status-dot status-danger';
      document.getElementById('ops-test-body').textContent = err.message;
    }).finally(function () {
      window.clearTimeout(progressTimer);
      setLoading(btn, false);
    });
  }

  // ── 审批中心：关闭并放弃（本期唯一写操作）────────────────────────
  // 令牌只存内存变量，请求后立即清空；不写 localStorage、不打日志。
  function initAbandon() {
    var dialog = document.getElementById('abandon-dialog');
    if (!dialog) return;
    var runIdInput = document.getElementById('abandon-run-id');
    var reasonInput = document.getElementById('abandon-reason');
    var tokenInput = document.getElementById('abandon-token');
    var statusEl = document.getElementById('abandon-status');
    var cancelBtn = document.getElementById('abandon-cancel');
    var form = document.getElementById('abandon-form');
    var currentRunId = '';

    function openDialog(runId) {
      currentRunId = runId;
      runIdInput.textContent = runId;
      reasonInput.value = '';
      tokenInput.value = '';
      statusEl.textContent = '';
      if (typeof dialog.showModal === 'function') dialog.showModal();
      else dialog.setAttribute('open', '');
      reasonInput.focus();
    }

    function closeDialog() {
      if (typeof dialog.close === 'function') dialog.close();
      else dialog.removeAttribute('open');
      tokenInput.value = '';
    }

    $$('[data-abandon-run]').forEach(function (btn) {
      btn.addEventListener('click', function () {
        openDialog(btn.getAttribute('data-abandon-run') || '');
      });
    });
    if (cancelBtn) cancelBtn.addEventListener('click', closeDialog);

    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var reason = (reasonInput.value || '').trim();
      var token = tokenInput.value || '';
      if (!reason) {
        statusEl.textContent = '放弃原因必填（1–500 字）。';
        return;
      }
      if (!token) {
        statusEl.textContent = '请输入审批令牌（X-HITL-Approver-Token）。';
        return;
      }
      statusEl.textContent = '提交中…';
      fetch('/dashboard/api/product/runs/' + encodeURIComponent(currentRunId) + '/abandon', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-HITL-Approver-Token': token },
        body: JSON.stringify({ reason: reason })
      }).then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (data) {
          if (res.ok) {
            closeDialog();
            toast(data.already ? '该运行已是 abandoned，无需重复操作' : '已放弃并写入审计', 'success');
            window.setTimeout(function () { window.location.reload(); }, 600);
          } else if (res.status === 503) {
            statusEl.textContent = data.message || 'Web 审批未配置（web_approver_not_configured）。';
          } else if (res.status === 403) {
            statusEl.textContent = data.message || '审批令牌无效（403）。';
          } else if (res.status === 409) {
            statusEl.textContent = data.message || '运行被拒绝或锁被占用（409）。';
          } else if (res.status === 502) {
            statusEl.textContent = '运行已终结但审计写入失败（502），请按运行手册补写审计。';
          } else {
            statusEl.textContent = data.message || ('请求失败: ' + res.status);
          }
        });
      }).catch(function (err) {
        statusEl.textContent = '请求失败：' + err.message;
      }).finally(function () {
        tokenInput.value = '';
      });
    });
  }

  function initApprovalExecution() {
    var pushDialog = document.getElementById('push-dialog');
    var mergeDialog = document.getElementById('merge-dialog');
    if (!pushDialog && !mergeDialog) return;
    var currentPush = null;
    var currentMerge = null;

    function show(dialog) {
      if (typeof dialog.showModal === 'function') dialog.showModal();
      else dialog.setAttribute('open', '');
    }
    function hide(dialog) {
      if (typeof dialog.close === 'function') dialog.close();
      else dialog.removeAttribute('open');
    }
    function statusText(code) {
      return ({
        403: '令牌无效或审批人不在白名单（403）。',
        503: '服务前置条件不满足（503）：共享存储、MergeStore 或 GitHub 未配置。',
        409: '该审批已失效/已处理（409），请刷新页面。',
        410: '审批已过期（410）。',
        400: '请求字段不合法（400）。',
        502: '上游执行或审计失败（502）。'
      })[code] || ('请求失败：' + code);
    }

    if (pushDialog) {
      var pushForm = document.getElementById('push-form');
      var reason = document.getElementById('push-reason');
      var token = document.getElementById('push-token');
      var statusEl = document.getElementById('push-status');
      var choice = document.getElementById('push-choice');
      $$('[data-push-approve], [data-push-reject]').forEach(function (btn) {
        btn.addEventListener('click', function () {
          currentRunId = btn.getAttribute('data-push-approve') || btn.getAttribute('data-push-reject') || '';
          var pushDecision = btn.getAttribute('data-push-kind') === 'approve' ? 'approve' : 'reject';
          currentPush = {
            run_id: currentRunId,
            hitl_id: btn.getAttribute('data-push-hitl') || '',
            decision: pushDecision
          };
          document.getElementById('push-hitl-id').textContent = currentPush.hitl_id;
          document.getElementById('push-repo').textContent = btn.getAttribute('data-push-repo') || '—';
          document.getElementById('push-type').textContent = btn.getAttribute('data-push-type') || '—';
          if (choice) choice.textContent = pushDecision === 'approve' ? '批准推送' : '拒绝';
          var pushActionLabel = document.getElementById('push-action-label');
          if (pushActionLabel) pushActionLabel.textContent = pushDecision === 'approve' ? '批准推送' : '拒绝';
          document.getElementById('push-bundle').textContent = btn.getAttribute('data-push-bundle') || '—';
          document.getElementById('push-expires').textContent = btn.getAttribute('data-push-expires') || '未记录';
          document.getElementById('push-run-id').textContent = currentRunId;
          var pushExpires = Number(btn.getAttribute('data-push-expires') || '');
          var pushExpiresText = pushExpires
            ? ' · expires_at 剩余 ' + Math.max(0, Math.round((pushExpires - Date.now() / 1000) / 60)) + ' 分钟'
            : '';
          document.getElementById('push-context').textContent =
            '推送 ' + (btn.getAttribute('data-push-branch') || btn.getAttribute('data-push-repo') || '—')
            + ' · ' + (btn.getAttribute('data-push-type') || '推送审批') + pushExpiresText;
          document.getElementById('push-confirm').textContent =
            pushDecision === 'approve' ? '确认批准推送' : '确认拒绝';
          reason.value = '';
          token.value = '';
          statusEl.textContent = '';
          show(pushDialog);
          reason.focus();
        });
      });
      var currentRunId = '';
      document.getElementById('push-cancel').addEventListener('click', function () {
        hide(pushDialog);
        token.value = '';
      });
      pushForm.addEventListener('submit', function (event) {
        event.preventDefault();
        var reasonText = (reason.value || '').trim();
        var tokenValue = token.value || '';
        if (!reasonText || reasonText.length > 500) {
          statusEl.textContent = '决定原因必填（1–500 字）。';
          return;
        }
        if (!tokenValue) {
          statusEl.textContent = '请输入审批令牌。';
          return;
        }
        statusEl.textContent = '提交中…';
        fetch('/dashboard/api/product/runs/' + encodeURIComponent(currentRunId) + '/push-decision', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-HITL-Approver-Token': tokenValue },
          body: JSON.stringify({
            hitl_id: currentPush && currentPush.hitl_id || document.getElementById('push-hitl-id').textContent,
            decision: currentPush && currentPush.decision || 'reject',
            reason: reasonText
          })
        }).then(function (res) {
          return res.json().catch(function () { return {}; }).then(function (data) {
            if (res.ok) {
              hide(pushDialog);
              toast('决定已写入，等待 CLI 消费', 'success');
              window.setTimeout(function () { window.location.reload(); }, 600);
            } else {
              statusEl.textContent = data.message || statusText(res.status);
            }
          });
        }).catch(function (err) {
          statusEl.textContent = '请求失败：' + err.message;
        }).finally(function () {
          token.value = '';
        });
      });
    }

    if (mergeDialog) {
      var mergeForm = document.getElementById('merge-form');
      var mergeReason = document.getElementById('merge-reason');
      var mergeToken = document.getElementById('merge-token');
      var mergeStatus = document.getElementById('merge-status');
      var mergeChoice = document.getElementById('merge-choice');
      var confirmCheck = document.getElementById('merge-confirm-check');
      var confirmBtn = document.getElementById('merge-confirm');
      var currentMergeRunId = '';
      confirmCheck.addEventListener('change', function () {
        confirmBtn.disabled = !confirmCheck.checked;
      });
      $$('[data-merge-approve], [data-merge-reject]').forEach(function (btn) {
        btn.addEventListener('click', function () {
          currentMergeRunId = btn.getAttribute('data-merge-approve') || btn.getAttribute('data-merge-reject') || '';
          var decision = btn.getAttribute('data-merge-kind') || 'reject';
          currentMerge = { run_id: currentMergeRunId, decision: decision, head_sha: btn.getAttribute('data-merge-sha') || '' };
          if (mergeChoice) mergeChoice.textContent = decision === 'approve' ? '批准合并' : '拒绝';
          var mergeActionLabel = document.getElementById('merge-action-label');
          if (mergeActionLabel) mergeActionLabel.textContent = decision === 'approve' ? '批准合并' : '拒绝';
          document.getElementById('merge-run-id').textContent = currentMergeRunId;
          document.getElementById('merge-repo').textContent = btn.getAttribute('data-merge-repo') || '—';
          document.getElementById('merge-pr').textContent = btn.getAttribute('data-merge-pr') || '—';
          document.getElementById('merge-head-sha').textContent = currentMerge.head_sha || '—';
          document.getElementById('merge-confirm-sha').textContent = currentMerge.head_sha || '—';
          document.getElementById('merge-bundle').textContent = btn.getAttribute('data-merge-bundle') || '—';
          document.getElementById('merge-ci').textContent = btn.getAttribute('data-merge-ci') || '未记录';
          document.getElementById('merge-state').textContent = btn.getAttribute('data-merge-state') || 'awaiting_approval';
          var mergeCi = btn.getAttribute('data-merge-ci') || '';
          var mergeCiText = mergeCi.indexOf('success') === 0 ? 'checks 全绿' : (mergeCi || 'checks 未记录');
          document.getElementById('merge-context').textContent =
            '合并 ' + (btn.getAttribute('data-merge-pr') || '—').replace(/^.*\/pull\//, 'PR #')
            + (btn.getAttribute('data-merge-branch') ? ' ' + btn.getAttribute('data-merge-branch') : '')
            + ' · ' + mergeCiText;
          document.getElementById('merge-confirm').textContent =
            decision === 'approve' ? '确认批准合并' : '确认拒绝';
          mergeReason.value = '';
          mergeToken.value = '';
          confirmCheck.checked = false;
          confirmBtn.disabled = true;
          mergeStatus.textContent = '';
          show(mergeDialog);
          mergeReason.focus();
        });
      });
      document.getElementById('merge-cancel').addEventListener('click', function () {
        hide(mergeDialog);
        mergeToken.value = '';
      });
      mergeForm.addEventListener('submit', function (event) {
        event.preventDefault();
        var reasonText = (mergeReason.value || '').trim();
        var tokenValue = mergeToken.value || '';
        if (!reasonText || reasonText.length > 500) {
          mergeStatus.textContent = '决定原因必填（1–500 字）。';
          return;
        }
        if (!confirmCheck.checked || !currentMerge || !currentMerge.head_sha) {
          mergeStatus.textContent = '请勾选对当前 head_sha 执行该动作的确认。';
          return;
        }
        if (!tokenValue) {
          mergeStatus.textContent = '请输入审批令牌。';
          return;
        }
        mergeStatus.textContent = '提交中…';
        fetch('/dashboard/api/product/runs/' + encodeURIComponent(currentMergeRunId) + '/merge-decision', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-HITL-Approver-Token': tokenValue },
          body: JSON.stringify({
            decision: currentMerge.decision,
            reason: reasonText,
            head_sha: currentMerge.head_sha
          })
        }).then(function (res) {
          return res.json().catch(function () { return {}; }).then(function (data) {
            if (res.ok) {
              hide(mergeDialog);
              toast(data.status === 'merged' ? 'PR 已合并' : '已拒绝合并', 'success');
              window.setTimeout(function () { window.location.reload(); }, 600);
            } else {
              mergeStatus.textContent = data.message || statusText(res.status);
            }
          });
        }).catch(function (err) {
          mergeStatus.textContent = '请求失败：' + err.message;
        }).finally(function () {
          mergeToken.value = '';
        });
      });
    }
  }

  document.addEventListener('DOMContentLoaded', function () {
    initHealthChip();
    var page = document.body.dataset.page;
    if (page === 'overview') initOverview();
    if (page === 'knowledge') initKnowledge();
    if (page === 'knowledge-detail') initKnowledgeDetail();
    if (page === 'sessions') initSessions();
    if (page === 'session-detail') initSessionDetail();
    if (page === 'test') initTest();
    if (page === 'logs') initLogs();
    if (page === 'ops') initOps();
    if (page === 'product-approvals') {
      initAbandon();
      initApprovalExecution();
    }
    var refresh = document.getElementById('refresh-btn');
    if (refresh) {
      refresh.addEventListener('click', function () {
        window.location.reload();
      });
    }
  });
})();
