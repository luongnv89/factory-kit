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
    empty.hidden = hasRows;
    hosted.textContent = "hosted data: " + (data.hosted || "unknown");
  }

  window.loadTasks = function (code) {
    if (!code) {
      requestSeq += 1;
      clearTasks();
      setNote("");
      return;
    }
    var mine = ++requestSeq;
    setNote("");
    fetch("/api/v1/tasks", {
      method: "GET",
      headers: { "Authorization": "Bearer " + code }
    }).then(function (res) {
      if (mine !== requestSeq) {
        return null;
      }
      if (res.status === 401) {
        clearTasks();
        setNote("Tasks locked. Enter the access code again.");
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
