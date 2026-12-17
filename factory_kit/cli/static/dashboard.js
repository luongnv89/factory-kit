/* factorykit dashboard: memory-only access code, same-origin fetch,
   manual refresh. No storage, no external calls. */
(function () {
  "use strict";
  var code = null;
  var gate = document.getElementById("gate");
  var board = document.getElementById("board");
  var rows = document.getElementById("rows");
  var stuck = document.getElementById("stuck");
  var empty = document.getElementById("empty");
  var live = document.getElementById("live");
  var refresh = document.getElementById("refresh");
  var open = document.getElementById("open");
  var input = document.getElementById("code");
  var retry = document.getElementById("retry");

  function say(text) {
    live.textContent = text;
  }

  function render(data) {
    rows.textContent = "";
    var total = 0;
    data.stages.forEach(function (g) {
      total += g.count;
      var tr = document.createElement("tr");
      tr.className = g.count > 0 ? "active" : "empty";
      var stage = document.createElement("td");
      stage.textContent = g.stage;
      var count = document.createElement("td");
      count.className = "count";
      count.textContent = String(g.count);
      tr.appendChild(stage);
      tr.appendChild(count);
      rows.appendChild(tr);
    });
    stuck.textContent = String(data.stuck);
    empty.hidden = total > 0;
  }

  function fail() {
    code = null;
    board.hidden = true;
    gate.hidden = false;
    input.value = "";
    input.focus();
    say("Could not load status. Check the access code and try again.");
  }

  function load() {
    if (!code) {
      return;
    }
    retry.hidden = true;
    say("loading…");
    refresh.disabled = true;
    open.disabled = true;
    fetch("/api/v1/status", {
      method: "GET",
      headers: { "Authorization": "Bearer " + code }
    }).then(function (res) {
      if (res.status === 401) {
        fail();
        return null;
      }
      if (!res.ok) {
        throw new Error("status " + res.status);
      }
      return res.json();
    }).then(function (data) {
      if (data === null) {
        return;
      }
      render(data);
      gate.hidden = true;
      board.hidden = false;
      say("updated " + new Date().toLocaleTimeString());
      if (typeof window.loadGit === "function") {
        try {
          return window.loadGit(code);
        } catch (ignore) {
          return null;
        }
      }
      return null;
    }).catch(function () {
      board.hidden = true;
      gate.hidden = true;
      say("Status is temporarily unavailable. Try again.");
      retry.hidden = false;
      retry.focus();
    }).finally(function () {
      refresh.disabled = false;
      open.disabled = false;
    });
  }

  gate.addEventListener("submit", function (event) {
    event.preventDefault();
    var pasted = input.value.trim();
    input.value = "";
    if (!/^[A-Za-z0-9_-]+$/.test(pasted)) {
      say("Could not load status. Check the access code and try again.");
      input.focus();
      return;
    }
    code = pasted;
    load();
  });

  refresh.addEventListener("click", load);
  retry.addEventListener("click", load);
})();
