/* factorykit dashboard git panel: same-origin, manual refresh only.
   Every repository string is assigned with textContent; no HTML is built. */
(function () {
  "use strict";
  var root = document.getElementById("git");

  function node(tag, className, text) {
    var item = document.createElement(tag);
    if (className) {
      item.className = className;
    }
    if (text !== undefined) {
      item.textContent = text;
    }
    return item;
  }

  function missing(value) {
    return value === null || value === undefined;
  }

  function headText(head) {
    if (missing(head)) {
      return "unavailable";
    }
    if (head.branch && !head.sha) {
      return "unborn " + head.branch;
    }
    if (!head.branch && head.sha) {
      return "detached at " + head.sha;
    }
    if (head.branch && head.sha) {
      return head.branch + " at " + head.sha;
    }
    return "unavailable";
  }

  function headState(head) {
    if (missing(head)) {
      return "unavailable";
    }
    if (head.branch && !head.sha) {
      return "unborn";
    }
    if (!head.branch && head.sha) {
      return "detached";
    }
    if (head.branch && head.sha) {
      return "current";
    }
    return "unavailable";
  }

  function diffText(diff, unborn) {
    if (missing(diff)) {
      return "unavailable";
    }
    var scope = unborn ? "tracked index + worktree, unborn" :
      "tracked worktree against HEAD";
    return scope + " · +" + diff.added + " −" + diff.deleted +
      " · binary " + diff.binary;
  }

  function table(headers) {
    var tableNode = node("table", "git-table");
    var thead = node("thead");
    var tr = node("tr");
    headers.forEach(function (heading) {
      tr.appendChild(node("th", "", heading));
    });
    thead.appendChild(tr);
    tableNode.appendChild(thead);
    tableNode.appendChild(node("tbody"));
    return tableNode;
  }

  function fill(tableNode, rows) {
    var body = tableNode.querySelector("tbody");
    rows.forEach(function (cells) {
      var tr = node("tr");
      cells.forEach(function (cell) {
        tr.appendChild(node("td", cell.className, cell.text));
      });
      body.appendChild(tr);
    });
  }

  function panel(title, list, emptyText, headers, rower) {
    var box = node("section", "git-panel");
    box.appendChild(node("h3", "", title));
    if (missing(list)) {
      box.appendChild(node("p", "hint", "unavailable"));
      return box;
    }
    if (list.length === 0) {
      box.appendChild(node("p", "hint", emptyText));
      return box;
    }
    var scroll = node("div", "git-scroll");
    var ledger = table(headers);
    fill(ledger, list.map(rower));
    scroll.appendChild(ledger);
    box.appendChild(scroll);
    return box;
  }

  function render(data) {
    root.textContent = "";
    var heading = node("div", "row spread git-heading");
    heading.appendChild(node("h2", "", "Git"));
    heading.appendChild(node("span", "git-state", headState(data && data.head)));
    root.appendChild(heading);

    if (!data || data.version !== 1) {
      root.appendChild(node("p", "hint", "git state unavailable"));
      return;
    }

    var summary = node("div", "git-summary");
    summary.appendChild(node("div", "git-line",
      "head · " + headText(data.head)));
    summary.appendChild(node("div", "git-line",
      "diff · " + diffText(data.diff,
        !!(data.head && data.head.branch && !data.head.sha))));
    root.appendChild(summary);

    var grid = node("div", "git-grid");
    grid.appendChild(panel("commits", data.commits, "no commits",
      ["sha", "subject"], function (commit) {
        return [
          { className: "mono", text: commit.sha },
          { className: "wrap", text: commit.subject }
        ];
      }));
    grid.appendChild(panel("changes", data.changes, "clean — zero changes",
      ["status", "path"], function (change) {
        return [
          { className: "mono", text: change.status },
          { className: "wrap", text: change.path }
        ];
      }));
    root.appendChild(grid);

    root.appendChild(panel("worktrees", data.worktrees, "no worktrees",
      ["name", "branch", "sha", "state"], function (worktree) {
        return [
          { className: "wrap", text: worktree.name },
          { className: "wrap", text: worktree.branch || "detached" },
          { className: "mono", text: worktree.sha || "unborn" },
          { className: "", text: worktree.current ? "current" : "linked" }
        ];
      }));
  }

  var requestSeq = 0;
  window.loadGit = function (code, locked) {
    var mine = ++requestSeq;
    if (!code) {
      root.textContent = "";
      return;
    }
    return fetch("/api/v1/git", {
      method: "GET",
      headers: { "Authorization": "Bearer " + code }
    }).then(function (res) {
      if (mine !== requestSeq) return null;
      if (res.status === 401) {
        locked();
        return null;
      }
      if (!res.ok) {
        throw new Error("git status " + res.status);
      }
      return res.json();
    }).then(function (data) {
      if (mine === requestSeq) {
        render(data);
      }
    }).catch(function () {
      if (mine === requestSeq) {
        render(null);
      }
    });
  };
})();
