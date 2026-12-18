/* factorykit task board: independent same-origin bearer fetch. DOM text
   only; no storage, no markup injection, no extra refresh control. */
(function () {
  "use strict";

  var section = document.getElementById("tasks");
  var list = document.getElementById("task-list");
  var empty = document.getElementById("tasks-empty");
  var note = document.getElementById("tasks-note");
  var hosted = document.getElementById("tasks-hosted");
  var requestSeq = 0;
  var hasRows = false;
  var panel = document.getElementById("thread");
  var draft = document.getElementById("thread-text");
  var actions = document.getElementById("thread-actions");
  var result = document.getElementById("thread-result");
  var historyList = document.getElementById("thread-history");
  var state = document.getElementById("thread-state");
  var selected = null;
  var session = null;
  var timer;

  function button(label, run) {
    var node = document.createElement("button");
    node.type = "button";
    node.textContent = label;
    node.addEventListener("click", run);
    return node;
  }

  function closeThread() {
    clearTimeout(timer);
    selected = null;
    panel.hidden = true;
    draft.value = "";
    draft.disabled = true;
    actions.textContent = historyList.textContent = result.textContent = state.textContent = "";
    document.getElementById("thread-title").textContent = "";
  }

  document.getElementById("thread-close").addEventListener("click", closeThread);

  function showThread(task) {
    closeThread();
    selected = { target: task.target, name: task.display };
    document.getElementById("thread-title").textContent = task.display + " · generation " + task.generation;
    panel.hidden = false;
    panel.scrollIntoView({ block: "nearest" });
    poll(selected);
  }

  function controls(item, view) {
    actions.textContent = "";
    draft.disabled = !view.actions.some(function (a) { return a === "message" || a === "follow-up"; });
    view.actions.forEach(function (action) {
      var label = {message: "Send note", "follow-up": "Record follow-up", pause: "Pause",
        resume: "Resume", cancel: "Cancel", retry: "Retry in new generation"}[action];
      var control = button(label, function () {
        var note = action === "message" || action === "follow-up";
        if (note && !draft.value.trim()) {
          draft.focus();
          return;
        }
        if (action !== "message" && !window.confirm(label + " for " + item.name + "?")) return;
        var cmd = { id: crypto.randomUUID(), action: action, revision: view.revision, confirmed: true };
        if (note) cmd.text = draft.value;
        item.pending = cmd;
        submit(item, view);
      });
      control.className = action;
      actions.appendChild(control);
    });
  }

  async function request(item, view) {
    var headers = { "Authorization": "Bearer " + session.code, "X-Task": item.target };
    var opts = { headers: headers, redirect: "error" };
    if (view) {
      headers["X-CSRF"] = view.csrf;
      headers["Content-Type"] = "application/json";
      opts.method = "POST";
      opts.body = JSON.stringify(item.pending);
    }
    var response = await fetch("/api/v1/thread", opts);
    if (response.status === 401 && selected === item) session.locked();
    if (!response.ok) throw new Error("thread unavailable");
    return response.json();
  }

  async function submit(item, view) {
    if (selected !== item || item.sending) return;
    clearTimeout(timer);
    item.sending = true;
    item.sequence++;
    draft.disabled = true;
    actions.textContent = "";
    result.textContent = "Submitting…";
    try {
      var response = await request(item, view);
      if (selected !== item) return;
      result.textContent = response.termination || response.reason || response.recorded_outcome || response.outcome;
      if (response.ok && item.pending.text) draft.value = "";
      item.pending = null;
    } catch (_) {
      if (selected !== item) return;
      result.textContent = "Delivery unknown. Reconnecting…";
    }
    item.sending = false;
    poll(item);
  }

  async function poll(item) {
    if (selected !== item || item.sending) return;
    clearTimeout(timer);
    var seq = item.sequence = (item.sequence || 0) + 1;
    try {
      var view = await request(item);
      if (selected !== item || seq !== item.sequence) return;
      state.textContent = view.state + " · pause: " + view.pause +
        (view.attempt ? (view.state === "completed" ? " · last attempt " : " · active attempt ") +
          view.attempt : " · no active attempt");
      historyList.textContent = "";
      view.history.forEach(function (entry) {
        var row = document.createElement("li");
        var badge = document.createElement("strong");
        badge.textContent = entry.attempt_id + " · " +
          (entry.state === "queued" ? "queued — not delivered" : entry.state);
        badge.className = entry.state;
        row.appendChild(badge);
        row.appendChild(span("", "\n" + entry.text));
        historyList.appendChild(row);
      });
      if (item.pending) {
        result.textContent = "Delivery unknown. Check history before resubmitting.";
        actions.textContent = "";
        actions.appendChild(button("Resubmit same request", function () { submit(item, view); }));
      } else if (draft.value && item.revision !== view.revision) {
        draft.disabled = true;
        actions.textContent = "";
        result.textContent = "Target changed. Reopen this task to write a new note.";
      } else {
        item.revision = view.revision;
        controls(item, view);
      }
    } catch (_) {
      if (selected !== item || seq !== item.sequence) return;
      state.textContent = "Thread unavailable or unauthorized. Reconnecting…";
      actions.textContent = historyList.textContent = "";
      draft.disabled = true;
    }
    timer = setTimeout(function () { poll(item); }, 15000);
  }

  if (!section || !list || !empty || !note || !hosted) {
    return;
  }

  function setNote(text) {
    note.textContent = text;
    note.hidden = text === "";
  }

  function clearTasks() {
    list.textContent = "";
    hasRows = false;
    empty.hidden = true;
    hosted.textContent = "hosted data: unknown";
  }

  function span(className, text) {
    var node = document.createElement("span");
    node.className = className;
    node.textContent = text;
    return node;
  }

  function link(text, href, className) {
    var node = document.createElement("a");
    node.className = className;
    node.href = href;
    node.textContent = text;
    return node;
  }

  function heartbeatText(task) {
    var freshness = task.heartbeat && task.heartbeat.freshness ?
      task.heartbeat.freshness : "unknown";
    var at = task.heartbeat && task.heartbeat.at ? task.heartbeat.at : "unknown";
    return "heartbeat " + freshness + " · " + at;
  }

  function renderTask(task, index) {
    var item = document.createElement("li");
    item.className = "task-card";

    var head = document.createElement("div");
    head.className = "task-head";
    head.appendChild(span("task-name", task.display || "unknown"));
    head.appendChild(span("task-state", task.state || "unknown"));
    if (task.target) {
      head.appendChild(button("Chat & controls", function () { showThread(task); }));
    }
    item.appendChild(head);

    var meta = document.createElement("div");
    meta.className = "task-meta";
    meta.appendChild(span("task-stage", "stage " + (task.stage || "unknown")));
    meta.appendChild(span("task-harness", "harness " + (task.harness || "unknown")));
    meta.appendChild(span("task-heartbeat", heartbeatText(task)));
    if (typeof task.generation === "number") {
      meta.appendChild(span("task-generation", "generation " + task.generation));
    }
    item.appendChild(meta);

    if (task.blocked_reason) {
      var blocked = document.createElement("p");
      blocked.className = "task-blocked";
      blocked.textContent = "blocked: " + task.blocked_reason;
      item.appendChild(blocked);
    }

    var links = document.createElement("div");
    links.className = "task-links";
    if (task.links && task.links.checks) {
      var checks = link("hosted checks", task.links.checks, "task-link");
      checks.target = "_blank";
      checks.rel = "noopener noreferrer";
      links.appendChild(checks);
    }
    if (task.links && task.links.worktree) {
      links.appendChild(link("Worktree", "#worktree-" + index,
        "task-link"));
    }
    if (links.childNodes.length) {
      item.appendChild(links);
    }

    if (task.activity && task.activity.length) {
      var activityHeading = document.createElement("h3");
      activityHeading.className = "task-activity-heading";
      activityHeading.textContent = "Activity";
      item.appendChild(activityHeading);
      var activity = document.createElement("ol");
      activity.className = "task-activity";
      task.activity.forEach(function (event) {
        var row = document.createElement("li");
        row.textContent = event.label + " — " + event.at;
        activity.appendChild(row);
      });
      item.appendChild(activity);
    }

    if (task.links && task.links.worktree) {
      var worktree = document.createElement("div");
      worktree.className = "task-worktree";
      worktree.appendChild(span("task-worktree-label",
        "Worktree relative to state directory"));
      var path = document.createElement("code");
      path.className = "task-worktree-path";
      path.id = "worktree-" + index;
      path.setAttribute("tabindex", "-1");
      path.textContent = task.links.worktree;
      worktree.appendChild(path);
      item.appendChild(worktree);
    }
    return item;
  }

  function render(data) {
    list.textContent = "";
    var tasks = Array.isArray(data.tasks) ? data.tasks : [];
    tasks.forEach(function (task, index) {
      list.appendChild(renderTask(task, index));
    });
    hasRows = tasks.length > 0;
    if (selected) {
      if (tasks.some(function (task) { return task.target === selected.target; })) poll(selected);
      else closeThread();
    }
    empty.hidden = hasRows;
    hosted.textContent = "hosted data: " + (data.hosted || "unknown");
  }

  window.loadTasks = function (code, locked) {
    if (!code || !session || session.code !== code) closeThread();
    session = code ? { code: code, locked: locked } : null;
    if (!code) {
      requestSeq += 1;
      clearTasks();
      setNote("");
      return;
    }
    var mine = ++requestSeq;
    setNote("");
    return fetch("/api/v1/tasks", {
      method: "GET",
      headers: { "Authorization": "Bearer " + code }
    }).then(function (res) {
      if (mine !== requestSeq) {
        return null;
      }
      if (res.status === 401) {
        locked();
        return null;
      }
      if (!res.ok) {
        throw new Error("tasks " + res.status);
      }
      return res.json();
    }).then(function (data) {
      if (mine !== requestSeq || data === null) {
        return;
      }
      render(data);
      setNote("");
    }).catch(function () {
      if (mine !== requestSeq) {
        return;
      }
      var offline = typeof navigator !== "undefined" && navigator.onLine === false;
      var prefix = offline ? "Tasks are offline" : "Tasks are temporarily unavailable";
      setNote(prefix + (hasRows ? "; showing the last successful rows." : "."));
    });
  };
})();
