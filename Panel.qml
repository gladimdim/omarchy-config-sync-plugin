import QtQuick
import QtQuick.Controls
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Ui
import "Model.js" as Model

Panel {
  id: root
  moduleName: "gladimdim.config-sync"
  ipcTarget: "gladimdim.config-sync"
  manageIpc: false

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  readonly property color foreground: bar ? bar.foreground : Color.foreground
  readonly property color accent: Color.accent
  readonly property color urgent: Color.urgent
  readonly property color muted: Color.muted
  readonly property color dim: Qt.rgba(foreground.r, foreground.g, foreground.b, 0.65)
  // Diff line colors come from the theme's own palette when it has a usable
  // green and red; otherwise from a pair at the text's lightness.
  property var themePalette: ({})
  readonly property var diffPal: Model.diffPalette(themePalette)
  readonly property real textLightness: Math.max(0.35, Math.min(0.72, foreground.hslLightness))
  readonly property color diffAdd: diffPal ? diffPal.add : Qt.hsla(0.36, 0.55, textLightness, 1)
  readonly property color diffRemove: diffPal ? diffPal.remove : Qt.hsla(0.0, 0.65, textLightness, 1)
  readonly property string stateHome: Quickshell.env("XDG_STATE_HOME") || (Quickshell.env("HOME") + "/.local/state")
  readonly property color cardBg: Qt.rgba(foreground.r, foreground.g, foreground.b, 0.05)
  readonly property color cardBorder: Qt.rgba(foreground.r, foreground.g, foreground.b, 0.12)
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  readonly property string scriptPath: String(Qt.resolvedUrl("scripts/config_sync.py")).replace(/^file:\/\//, "")

  property bool busy: false
  property string lastError: ""
  property string lastMessage: ""
  property string pendingAction: ""
  property var pendingArgs: []
  property string pendingStdin: ""
  property string repoUrlInput: ""
  property int activeTab: 0
  property bool includeMachine: false
  property bool editingRepo: false
  property string confirmKind: ""
  property var bothPicks: ({})
  property var picks: ({})
  property var status: ({})
  property var inspect: null
  property var diffFiles: []
  property var shortcutDiffs: []
  property var pluginDiffs: []
  property var bundleDiffs: []
  property var pluginListDiffs: []
  property var themeDiff: null
  // Diffs fetched on demand, keyed by Model.lazyDiffKey: per-file diffs for
  // bundle rows, and the diffs of rows past the snapshot's diff budget.
  property var bundleDiffCache: ({})
  property string bundleDiffLoading: ""
  // Keys waiting for diffProc, so opening a second row while one loads is not dropped.
  property var diffQueue: []
  property bool openOnChanges: false
  // 0 normal, 1 half screen, 2 full screen. Cycled by the header button or "f".
  property int sizeMode: 0
  property bool showingHidden: false

  readonly property bool configured: !!(status && status.configured)
  readonly property string reportedSyncState: String((status && status.sync_state) || (configured ? "in-sync" : "not-configured"))
  readonly property string syncState: {
    var raw = reportedSyncState
    // File-level "incoming" with nothing to review (comment-only bindings.lua,
    // hidden rows) must not keep the header on Incoming updates.
    if ((raw === "remote-ahead" || raw === "local-ahead") && !hasReviewable) {
      var ahead = Number((status && status.ahead) || 0)
      var behind = Number((status && status.behind) || 0)
      if (ahead === 0 && behind === 0)
        return "in-sync"
    }
    return raw
  }
  readonly property bool alarming: syncState === "conflicts" || syncState === "diverged" || syncState === "invalid" || syncState === "stale"
  readonly property bool pending: syncState === "ready" || syncState === "empty" || syncState === "remote-ahead" || syncState === "local-ahead" || alarming
  readonly property color stateColor: alarming ? urgent : (pending ? accent : foreground)
  readonly property var tabs: [
    { name: "Overview", icon: "󰘿" },
    { name: "Changes", icon: "󰦓" },
    { name: "Configs", icon: "󰒓" }
  ]
  readonly property var allReviewItems: incomingItems.concat(outgoingItems).concat(bothItems)
  // Deletions are opt-in, so they are only ever a surprise if the confirm step stays silent.
  function selectedRemovals(direction) {
    var _ = root.picks
    var items = direction === "apply" ? incomingItems : outgoingItems
    var out = []
    for (var i = 0; i < items.length; i++) {
      var it = items[i]
      if (it.removal && root.isPicked(it.kind, it.itemId)) out.push(it.label)
    }
    return out
  }

  readonly property var hiddenMap: {
    var map = {}
    var list = (status && status.hidden) ? status.hidden : []
    for (var i = 0; i < list.length; i++) {
      map[list[i]] = true
    }
    return map
  }

  readonly property var incomingFiles: Model.filesByStatus(otherFiles, ["repo", "added-repo"])
  readonly property var localFiles: Model.filesByStatus(otherFiles, ["local", "added-local"])
  readonly property var bothFiles: Model.filesByStatus(otherFiles, ["both"])
  readonly property var differsFiles: Model.filesByStatus(otherFiles, ["differs"])
  readonly property var conflictFiles: (status && status.conflicts) ? status.conflicts : []
  readonly property var otherFiles: {
    var out = []
    for (var i = 0; i < diffFiles.length; i++) {
      var f = diffFiles[i]
      if (f.status === "identical" || f.status === "machine") continue
      if (!includeMachine && !f.portable) continue
      if (Model.isBundledPath(f.path)) continue
      if (f.group === "theme" && f.path !== "omarchy/theme.name") continue
      // Per-shortcut rows replace the whole bindings.lua file. If the parser
      // found no bind-level drift (comments, or unbind-then-bind that used to
      // collapse), keep the file so Incoming/Outgoing is not an empty header.
      if (f.path === "hypr/bindings.lua" && Model.hasVisibleShortcutDiffs(shortcutDiffs, hiddenMap)) continue
      out.push(f)
    }
    return out
  }
  readonly property var incomingShortcuts: Model.filesByStatus(shortcutDiffs, ["repo", "added-repo"])
  readonly property var incomingAddedShortcuts: Model.filesByStatus(shortcutDiffs, ["added-repo"])
  readonly property var incomingChangedShortcuts: Model.filesByStatus(shortcutDiffs, ["repo"])
  readonly property var localShortcuts: Model.filesByStatus(shortcutDiffs, ["local", "added-local"])
  readonly property var localAddedShortcuts: Model.filesByStatus(shortcutDiffs, ["added-local"])
  readonly property var localChangedShortcuts: Model.filesByStatus(shortcutDiffs, ["local"])
  readonly property var bothShortcuts: Model.filesByStatus(shortcutDiffs, ["both"])
  readonly property var incomingPlugins: Model.filesByStatus(pluginDiffs, ["repo", "added-repo"])
  readonly property var localPlugins: Model.filesByStatus(pluginDiffs, ["local", "added-local"])
  readonly property var bothPlugins: Model.filesByStatus(pluginDiffs, ["both"])
  readonly property var differsPlugins: Model.filesByStatus(pluginDiffs, ["differs"])
  readonly property var incomingBundles: Model.filesByStatus(bundleDiffs, ["repo", "added-repo", "differs"])
  readonly property var localBundles: Model.filesByStatus(bundleDiffs, ["local", "added-local"])
  readonly property var bothBundles: Model.filesByStatus(bundleDiffs, ["both"])
  readonly property var incomingPluginList: Model.filesByStatus(pluginListDiffs, ["repo", "added-repo"])
  readonly property var outgoingPluginList: Model.filesByStatus(pluginListDiffs, ["local", "added-local"])
  // Git plugins whose histories diverged: neither side is newer.
  readonly property var bothPluginList: Model.filesByStatus(pluginListDiffs, ["both"])
  readonly property var incomingTheme: {
    if (!themeDiff) return []
    var st = String(themeDiff.status)
    if (st === "repo" || st === "added-repo" || st === "differs") return [themeDiff]
    return []
  }
  readonly property var outgoingTheme: {
    if (!themeDiff) return []
    var st = String(themeDiff.status)
    if (st === "local" || st === "added-local") return [themeDiff]
    return []
  }
  readonly property var bothTheme: {
    if (!themeDiff) return []
    if (String(themeDiff.status) === "both") return [themeDiff]
    return []
  }
  readonly property var incomingItems: Model.buildIncomingItems(incomingTheme, incomingAddedShortcuts, incomingChangedShortcuts, incomingBundles, incomingFiles.concat(differsFiles), diffFiles, hiddenMap, incomingPluginList)
  readonly property var outgoingItems: Model.buildOutgoingItems(outgoingTheme, localAddedShortcuts, localChangedShortcuts, localBundles, localFiles, diffFiles, hiddenMap, outgoingPluginList)
  readonly property var bothItems: Model.buildBothItems(bothTheme, bothShortcuts, bothBundles, bothFiles, diffFiles, hiddenMap, bothPluginList)
  readonly property var hiddenItems: Model.buildHiddenItems((themeDiff ? [themeDiff] : []), shortcutDiffs, bundleDiffs, diffFiles, diffFiles, hiddenMap, pluginListDiffs)
  readonly property int incomingCount: incomingItems.length
  readonly property int outgoingCount: outgoingItems.length
  readonly property int bothCount: bothItems.length
  readonly property int hiddenCount: hiddenItems.length
  readonly property int incomingPicked: {
    var _ = picks
    return Model.pickedInItems(incomingItems, picks)
  }
  readonly property int outgoingPicked: {
    var _ = picks
    return Model.pickedInItems(outgoingItems, picks)
  }
  readonly property int bothPicked: {
    var _ = picks
    return Model.pickedInItems(bothItems, picks)
  }
  readonly property bool hasReviewable: incomingCount + outgoingCount + bothCount + conflictFiles.length > 0
  readonly property int unresolvedBoth: {
    var n = 0
    var i
    for (i = 0; i < bothFiles.length; i++) {
      var side = bothPicks[bothFiles[i].path]
      // A Merge pick left over from before the file stopped merging cleanly
      // would otherwise be skipped by both Apply and Publish without a word.
      if (isPicked("f", bothFiles[i].path) && (!side || (side === "merge" && !bothFiles[i].mergeable))) n++
    }
    for (i = 0; i < bothShortcuts.length; i++) {
      if (isPicked("s", bothShortcuts[i].keys) && !bothPicks["s:" + bothShortcuts[i].keys]) n++
    }
    for (i = 0; i < bothPlugins.length; i++) {
      // A plugin is only ever rendered as its plugin:<id> bundle row, so that
      // row's Keep local / Take repo pick is the one the user can actually
      // make. Gating on the p: key alone leaves Apply permanently blocked.
      if (isPicked("p", bothPlugins[i].id)
          && !bothPicks["p:" + bothPlugins[i].id]
          && !bothPicks["g:plugin:" + bothPlugins[i].id]) n++
    }
    for (i = 0; i < bothBundles.length; i++) {
      if (isPicked("g", bothBundles[i].id) && !bothPicks["g:" + bothBundles[i].id]) n++
    }
    if (themeDiff && themeDiff.status === "both" && isPicked("t", "selected") && !bothPicks["t:selected"]) n++
    return n
  }

  function hideItem(kind, id) {
    var key = pickId(kind, id)
    run(["hide", key])
  }

  function unhideItem(kind, id) {
    var key = pickId(kind, id)
    run(["unhide", key])
  }

  function unhideAll() {
    run(["unhide", "--all"])
  }

  function refresh(fetch) {
    run(["snapshot"].concat(fetch ? ["--fetch"] : []))
  }

  function connectRepo() {
    var url = String(repoUrlInput || "").trim()
    if (!url) {
      lastError = "Paste a git URL or a local path to your omarchy-config repo."
      return
    }
    lastError = ""
    run(["connect", "--stdin"], url)
  }

  function cloneMap(obj) {
    var next = {}
    var keys = Object.keys(obj || {})
    for (var i = 0; i < keys.length; i++) next[keys[i]] = obj[keys[i]]
    return next
  }

  function pickId(kind, id) { return kind + ":" + id }

  function isPicked(kind, id) { return !!picks[pickId(kind, id)] }

  function togglePick(kind, id) {
    var key = pickId(kind, id)
    var next = cloneMap(picks)
    next[key] = !next[key]
    picks = next
  }

  function setPicked(kind, id, on) {
    var next = cloneMap(picks)
    next[pickId(kind, id)] = on
    picks = next
  }

  function seedPicks() {
    var next = {}
    var i, key, item
    for (i = 0; i < otherFiles.length; i++) {
      item = otherFiles[i]
      key = pickId("f", item.path)
      next[key] = (key in picks) ? picks[key] : !!(item.default_apply || item.default_publish || item.status === "differs")
    }
    for (i = 0; i < shortcutDiffs.length; i++) {
      item = shortcutDiffs[i]
      key = pickId("s", item.keys)
      next[key] = (key in picks) ? picks[key] : !!(item.default_apply || item.default_publish)
    }
    for (i = 0; i < pluginDiffs.length; i++) {
      item = pluginDiffs[i]
      key = pickId("p", item.id)
      // Plugins run code: never default-check an incoming one, only ever an outgoing publish.
      next[key] = (key in picks) ? picks[key] : !!item.default_publish
    }
    for (i = 0; i < bundleDiffs.length; i++) {
      item = bundleDiffs[i]
      key = pickId("g", item.id)
      // Hooks/agents/branding/extensions/bin run code or steer an agent: same rule as plugins.
      next[key] = (key in picks) ? picks[key] : !!item.default_publish
    }
    // Diverged rows are listed too: publishing one replaces the commit another
    // machine listed, so it is only ever an explicit tick (default_publish is false).
    var listRows = outgoingPluginList.concat(bothPluginList)
    for (i = 0; i < listRows.length; i++) {
      item = listRows[i]
      key = pickId("l", item.id)
      next[key] = (key in picks) ? picks[key] : !!item.default_publish
    }
    if (themeDiff) {
      key = pickId("t", "selected")
      next[key] = (key in picks) ? picks[key] : !!(themeDiff.default_apply || themeDiff.default_publish || themeDiff.status === "differs")
    }
    function seedReview(list) {
      var rows = list || []
      var ri, row, rkey, st
      for (ri = 0; ri < rows.length; ri++) {
        row = rows[ri]
        rkey = pickId(row.kind, row.itemId)
        if (rkey in next || row.pickable === false) continue
        st = String(row.status || "")
        next[rkey] = st === "repo" || st === "added-repo" || st === "differs" || st === "local" || st === "added-local" || st === "both"
      }
    }
    seedReview(incomingItems)
    seedReview(outgoingItems)
    seedReview(bothItems)
    picks = next
    // A merge that overlaps nowhere loses nothing, so it starts as the choice.
    var sides = cloneMap(bothPicks)
    var seeded = false
    for (i = 0; i < otherFiles.length; i++) {
      item = otherFiles[i]
      if (item.default_side && !(item.path in sides)) {
        sides[item.path] = item.default_side
        seeded = true
      }
    }
    if (seeded) bothPicks = sides
  }

  function reviewChanges() { activeTab = 1 }

  function shortcutDiffFor(keys) {
    var k = String(keys || "")
    for (var i = 0; i < shortcutDiffs.length; i++)
      if (String(shortcutDiffs[i].keys) === k) return shortcutDiffs[i]
    return null
  }

  function pluginDiffFor(id) {
    var k = String(id || "")
    for (var i = 0; i < pluginDiffs.length; i++)
      if (String(pluginDiffs[i].id) === k) return pluginDiffs[i]
    return null
  }

  function fileDiffFor(path) {
    var k = String(path || "")
    for (var i = 0; i < otherFiles.length; i++)
      if (String(otherFiles[i].path) === k) return otherFiles[i]
    return null
  }

  // Tick or untick every pickable row of one Change section.
  function pickItems(items, on) {
    var next = cloneMap(picks)
    for (var i = 0; i < (items || []).length; i++) {
      var row = items[i]
      if (row.pickable === false) continue
      next[pickId(row.kind, row.itemId)] = on
    }
    picks = next
  }

  function bulkPick(mode) {
    var next = cloneMap(picks)
    var keys = Object.keys(next)
    var i, k, on
    function sideOf(key) {
      if (key.indexOf("s:") === 0) {
        for (i = 0; i < shortcutDiffs.length; i++)
          if (pickId("s", shortcutDiffs[i].keys) === key)
            return shortcutDiffs[i].status
      } else if (key.indexOf("p:") === 0) {
        for (i = 0; i < pluginDiffs.length; i++)
          if (pickId("p", pluginDiffs[i].id) === key)
            return pluginDiffs[i].status
      } else if (key.indexOf("f:") === 0) {
        for (i = 0; i < otherFiles.length; i++)
          if (pickId("f", otherFiles[i].path) === key)
            return otherFiles[i].status
      } else if (key.indexOf("g:") === 0) {
        for (i = 0; i < bundleDiffs.length; i++)
          if (pickId("g", bundleDiffs[i].id) === key)
            return bundleDiffs[i].status
      } else if (key.indexOf("l:") === 0) {
        for (i = 0; i < outgoingPluginList.length; i++)
          if (pickId("l", outgoingPluginList[i].id) === key)
            return outgoingPluginList[i].status
      } else if (key === pickId("t", "selected") && themeDiff) {
        return themeDiff.status
      }
      return ""
    }
    for (var ki = 0; ki < keys.length; ki++) {
      k = keys[ki]
      var st = sideOf(k)
      if (mode === "all") on = true
      else if (mode === "none") on = false
      else if (mode === "in") on = st === "repo" || st === "added-repo" || st === "differs" || st === "both"
      else on = st === "local" || st === "added-local" || st === "differs" || st === "both"
      next[k] = on
    }
    picks = next
  }

  function selectedApplyFiles() {
    var out = []
    var i, f
    for (i = 0; i < otherFiles.length; i++) {
      f = otherFiles[i]
      if (!isPicked("f", f.path)) continue
      if (f.status === "both") {
        if (bothPicks[f.path] === "repo") out.push(f.path)
        continue
      }
      if (f.status === "repo" || f.status === "added-repo" || f.status === "differs") out.push(f.path)
    }
    return out
  }

  // Both Apply and Publish carry a Merge: Apply writes it here, Publish writes
  // it to the repo, and the row then waits on the other button.
  function selectedMergeFiles() {
    var out = []
    for (var i = 0; i < otherFiles.length; i++) {
      var f = otherFiles[i]
      if (f.status === "both" && f.mergeable && isPicked("f", f.path) && bothPicks[f.path] === "merge") out.push(f.path)
    }
    return out
  }

  function selectedPublishFiles() {
    var out = []
    var i, f
    for (i = 0; i < otherFiles.length; i++) {
      f = otherFiles[i]
      if (!isPicked("f", f.path)) continue
      if (f.status === "both") {
        if (bothPicks[f.path] === "local") out.push(f.path)
        continue
      }
      if (f.status === "local" || f.status === "added-local" || f.status === "differs") out.push(f.path)
    }
    return out
  }

  function shortcutPortableFor(s, direction) {
    if (!s) return true
    if (s.status === "both")
      return direction === "apply" ? s.repo_portable !== false : s.local_portable !== false
    return s.portable !== false
  }

  function selectedApplyShortcuts() {
    var out = []
    var i, s
    for (i = 0; i < shortcutDiffs.length; i++) {
      s = shortcutDiffs[i]
      if (!isPicked("s", s.keys)) continue
      if (!shortcutPortableFor(s, "apply")) continue
      if (s.status === "both") {
        if (bothPicks["s:" + s.keys] === "repo") out.push(s.keys)
        continue
      }
      if (s.status === "added-repo" || s.status === "repo" || s.status === "differs") out.push(s.keys)
    }
    return out
  }

  function selectedPublishShortcuts() {
    var out = []
    var i, s
    for (i = 0; i < shortcutDiffs.length; i++) {
      s = shortcutDiffs[i]
      if (!isPicked("s", s.keys)) continue
      if (!shortcutPortableFor(s, "publish")) continue
      if (s.status === "both") {
        if (bothPicks["s:" + s.keys] === "local") out.push(s.keys)
        continue
      }
      if (s.status === "added-local" || s.status === "local") out.push(s.keys)
    }
    return out
  }

  function pluginIdFromBundle(id) {
    var raw = String(id || "")
    if (raw.indexOf("plugin:") === 0) return raw.substring(7)
    return raw
  }

  function selectedApplyPlugins() {
    var out = []
    var seen = {}
    var i, b, pid
    for (i = 0; i < bundleDiffs.length; i++) {
      b = bundleDiffs[i]
      if (b.kind !== "plugin" || !isPicked("g", b.id)) continue
      if (b.status === "both") {
        if (bothPicks["g:" + b.id] !== "repo") continue
      } else if (!(b.status === "added-repo" || b.status === "repo" || b.status === "differs")) {
        continue
      }
      pid = b.plugin_id || pluginIdFromBundle(b.id)
      if (pid && !seen[pid]) { seen[pid] = true; out.push(pid) }
    }
    for (i = 0; i < incomingItems.length; i++) {
      b = incomingItems[i]
      if (b.kind !== "g" || b.typeLabel !== "Plugin" || !isPicked("g", b.itemId)) continue
      pid = pluginIdFromBundle(b.itemId)
      if (pid && !seen[pid]) { seen[pid] = true; out.push(pid) }
    }
    return out
  }

  function selectedBundleFiles(direction) {
    var out = []
    var i, b, j
    for (i = 0; i < bundleDiffs.length; i++) {
      b = bundleDiffs[i]
      if (b.kind === "plugin") continue
      if (!isPicked("g", b.id)) continue
      if (b.status === "both") {
        if (direction === "apply" && bothPicks["g:" + b.id] !== "repo") continue
        if (direction === "publish" && bothPicks["g:" + b.id] !== "local") continue
      } else if (direction === "apply") {
        if (!(b.status === "added-repo" || b.status === "repo" || b.status === "differs")) continue
      } else if (!(b.status === "added-local" || b.status === "local" || b.status === "differs")) continue
      var list = b.files || []
      for (j = 0; j < list.length; j++) out.push(list[j])
    }
    return out
  }

  function selectedApplyTheme() {
    if (!themeDiff || !isPicked("t", "selected")) return false
    if (themeDiff.status === "both") return bothPicks["t:selected"] === "repo"
    return themeDiff.status === "added-repo" || themeDiff.status === "repo" || themeDiff.status === "differs"
  }

  function selectedPublishTheme() {
    if (!themeDiff || !isPicked("t", "selected")) return false
    if (themeDiff.status === "both") return bothPicks["t:selected"] === "local"
    return themeDiff.status === "added-local" || themeDiff.status === "local" || themeDiff.status === "differs"
  }

  function selectedPublishPlugins() {
    var out = []
    var seen = {}
    var i, b, pid
    for (i = 0; i < bundleDiffs.length; i++) {
      b = bundleDiffs[i]
      if (b.kind !== "plugin" || !isPicked("g", b.id)) continue
      if (b.status === "both") {
        if (bothPicks["g:" + b.id] !== "local") continue
      } else if (!(b.status === "added-local" || b.status === "local" || b.status === "differs")) {
        continue
      }
      pid = b.plugin_id || pluginIdFromBundle(b.id)
      if (pid && !seen[pid]) { seen[pid] = true; out.push(pid) }
    }
    for (i = 0; i < outgoingItems.length; i++) {
      b = outgoingItems[i]
      if (b.kind !== "g" || b.typeLabel !== "Plugin" || !isPicked("g", b.itemId)) continue
      pid = pluginIdFromBundle(b.itemId)
      if (pid && !seen[pid]) { seen[pid] = true; out.push(pid) }
    }
    return out
  }

  // Only outgoing rows are picks; installs and updates go through Omarchy.
  function selectedPublishListPlugins() {
    var out = []
    var rows = outgoingItems.concat(bothItems)
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i]
      if (row.kind === "l" && row.pickable !== false && isPicked("l", row.itemId)) out.push(row.itemId)
    }
    return out
  }

  function runPluginAction(action, id) {
    if (action === "install") run(["install-plugin", id])
    else if (action === "update") run(["update-plugin", id])
    else if (action === "reinstall") run(["reinstall-plugin", id])
    else if (action === "checkout") run(["checkout-plugin", id])
  }

  function loadBundleDiff(id) {
    diffQueue = Model.queueDiff(diffQueue, bundleDiffCache, bundleDiffLoading, id)
    nextBundleDiff()
  }

  function diffProcStopped() {
    if (!diffProc.running && bundleDiffLoading !== "") storeBundleDiff("")
    nextBundleDiff()
  }

  function nextBundleDiff() {
    if (diffProc.running || bundleDiffLoading !== "" || diffQueue.length === 0) return
    var id = diffQueue[0]
    diffQueue = diffQueue.slice(1)
    if (bundleDiffCache[id]) {
      nextBundleDiff()
      return
    }
    bundleDiffLoading = id
    diffProc.command = ["python3", "-u", root.scriptPath].concat(Model.lazyDiffArgs(id))
    diffProc.running = true
  }

  function storeBundleDiff(text) {
    var id = bundleDiffLoading
    if (!id) return
    bundleDiffLoading = ""
    var entry = { files: [], more: 0, preview: "", choices: null, error: "" }
    try {
      var data = JSON.parse(String(text || "").trim())
      if (data.ok && data.bundle_diff) {
        entry.files = data.bundle_diff.files || []
        entry.more = Number(data.bundle_diff.more || 0)
      } else if (data.ok && data.row_diff) {
        entry.preview = String(data.row_diff.preview || "")
        entry.choices = data.row_diff.choices || null
      } else {
        entry.error = String(data.error || "Could not load the diff.")
      }
    } catch (e) {
      entry.error = "Could not load the diff."
    }
    var next = {}
    var keys = Object.keys(bundleDiffCache)
    for (var i = 0; i < keys.length; i++) next[keys[i]] = bundleDiffCache[keys[i]]
    next[id] = entry
    bundleDiffCache = next
    Qt.callLater(root.nextBundleDiff)
  }

  function selectSide(kind, id, side) {
    setPick(kind === "f" ? id : (kind + ":" + id), side)
    setPicked(kind, id, true)
  }

  function requestApply() {
    if (unresolvedBoth > 0) {
      lastError = "Pick Keep local, Take repo, or Merge for each file that changed on both sides."
      activeTab = 1
      return
    }
    if (conflictFiles.length > 0) {
      lastError = "Resolve git merge conflicts before applying."
      activeTab = 1
      return
    }
    if (selectedApplyFiles().length + selectedMergeFiles().length + selectedApplyShortcuts().length + selectedApplyPlugins().length + selectedBundleFiles("apply").length === 0 && !selectedApplyTheme()) {
      lastError = "Check the incoming shortcuts, plugins, or files you want to apply."
      activeTab = 1
      return
    }
    confirmKind = "apply"
  }

  function requestPublish() {
    if (unresolvedBoth > 0) {
      lastError = "Pick Keep local, Take repo, or Merge for each file that changed on both sides."
      activeTab = 1
      return
    }
    if (conflictFiles.length > 0) {
      lastError = "Resolve git merge conflicts before publishing."
      activeTab = 1
      return
    }
    if (selectedPublishFiles().length + selectedMergeFiles().length + selectedPublishShortcuts().length + selectedPublishPlugins().length + selectedPublishListPlugins().length + selectedBundleFiles("publish").length === 0 && !selectedPublishTheme() && Number(status.ahead || 0) === 0) {
      lastError = "Check the local shortcuts, plugins, or files you want to publish."
      activeTab = 1
      return
    }
    confirmKind = "publish"
  }

  function confirmCurrent() {
    var kind = confirmKind
    confirmKind = ""
    if (kind === "apply") {
      var files = selectedApplyFiles().concat(selectedBundleFiles("apply"))
      var args = ["apply", "--explicit", "--files", files.join(",")]
      if (includeMachine) args.push("--include-machine")
      var ashort = selectedApplyShortcuts()
      var aplugs = selectedApplyPlugins()
      var ai
      for (ai = 0; ai < ashort.length; ai++) args.push("--shortcut", ashort[ai])
      for (ai = 0; ai < aplugs.length; ai++) args.push("--plugin", aplugs[ai])
      var amerge = selectedMergeFiles()
      for (ai = 0; ai < amerge.length; ai++) args.push("--merge", amerge[ai])
      if (selectedApplyTheme()) args.push("--theme")
      run(args)
    } else if (kind === "publish") {
      var pub = selectedPublishFiles().concat(selectedBundleFiles("publish"))
      var pargs = ["publish", "--push", "--explicit", "--files", pub.join(",")]
      if (includeMachine) pargs.push("--include-machine")
      var pshort = selectedPublishShortcuts()
      var pplugs = selectedPublishPlugins()
      var pi
      for (pi = 0; pi < pshort.length; pi++) pargs.push("--shortcut", pshort[pi])
      for (pi = 0; pi < pplugs.length; pi++) pargs.push("--plugin", pplugs[pi])
      var pmerge = selectedMergeFiles()
      for (pi = 0; pi < pmerge.length; pi++) pargs.push("--merge", pmerge[pi])
      var plist = selectedPublishListPlugins()
      for (pi = 0; pi < plist.length; pi++) pargs.push("--list-plugin", plist[pi])
      if (selectedPublishTheme()) pargs.push("--theme")
      run(pargs)
    } else if (kind === "disconnect") {
      run(["disconnect"])
      repoUrlInput = ""
      editingRepo = false
      bothPicks = ({})
    } else if (kind === "switch-repo") {
      editingRepo = false
      lastError = ""
      var targetUrl = String(repoUrlInput || "").trim()
      run(["connect", "--stdin"], targetUrl)
    } else if (kind === "resync-repo") {
      run(["resync", "--side", "repo"])
    } else if (kind === "resync-local") {
      // Diverged and fork-only plugin rows are only published when ticked.
      var rargs = ["resync", "--side", "local"]
      var rlist = selectedPublishListPlugins()
      for (var ri = 0; ri < rlist.length; ri++) rargs.push("--list-plugin", rlist[ri])
      run(rargs)
    }
  }

  function startEditRepo() {
    repoUrlInput = String((status && status.repo_url) || repoUrlInput || "")
    editingRepo = true
    activeTab = 0
    lastError = ""
  }

  function cancelEditRepo() {
    editingRepo = false
    repoUrlInput = String((status && status.repo_url) || "")
  }

  function saveEditRepo() {
    var url = String(repoUrlInput || "").trim()
    if (!url) {
      lastError = "Paste a git URL or a local path to the config repo."
      return
    }
    var current = String((status && status.repo_url) || "").replace(/\/+$/, "").replace(/\.git$/, "")
    var next = url.replace(/\/+$/, "").replace(/\.git$/, "")
    if (current && (next === current || next === current + ".git" || current === next + ".git")) {
      editingRepo = false
      lastMessage = "Already linked to that repo."
      return
    }
    confirmKind = "switch-repo"
  }

  function pullRemote() {
    run(["pull"])
  }

  function setPick(path, side) {
    var next = {}
    var keys = Object.keys(bothPicks)
    for (var i = 0; i < keys.length; i++) next[keys[i]] = bothPicks[keys[i]]
    next[path] = side
    bothPicks = next
  }

  function resolveConflict(path, side) {
    run(["resolve", path, "--side", side])
  }

  function openFile(path, localPath, repoPath) {
    var target = String(localPath || "").trim()
    if (!target) {
      target = String(repoPath || "").trim()
    }
    if (!target) {
      target = String(path || "").trim()
    }
    if (!target) return
    Quickshell.execDetached(["python3", root.scriptPath, "open", target])
  }

  function openTerminal(path, localPath, repoPath) {
    var target = String(localPath || "").trim()
    if (!target) {
      target = String(repoPath || "").trim()
    }
    if (!target) {
      target = String(path || "").trim()
    }
    if (!target) return
    Quickshell.execDetached(["python3", root.scriptPath, "terminal", target])
  }

  function applySnapshot(data) {
    status = data.status || {}
    inspect = data.inspect || null
    diffFiles = (data.diff && data.diff.files) ? data.diff.files : []
    shortcutDiffs = (data.diff && data.diff.shortcuts) ? data.diff.shortcuts : []
    pluginDiffs = (data.diff && data.diff.plugins) ? data.diff.plugins : []
    bundleDiffs = (data.diff && data.diff.bundles) ? data.diff.bundles : []
    pluginListDiffs = (data.diff && data.diff.plugin_list) ? data.diff.plugin_list : []
    themeDiff = (data.diff && data.diff.theme) ? data.diff.theme : null
    bundleDiffCache = ({})
    if (data.sync_state && status)
      status = Object.assign({}, status, { sync_state: data.sync_state })
    if (!editingRepo && status.repo_url)
      repoUrlInput = String(status.repo_url)
    Qt.callLater(function() {
      root.seedPicks()
      // An empty repo opens on Overview: the first-push card is the guide there.
      if (root.openOnChanges && root.syncState === "empty") {
        root.activeTab = 0
        root.openOnChanges = false
      } else if (root.openOnChanges && root.hasReviewable) {
        root.activeTab = 1
        root.openOnChanges = false
      } else {
        root.openOnChanges = false
      }
    })
  }

  function run(args, stdinData) {
    if (syncProc.running) {
      pendingArgs = args
      pendingStdin = String(stdinData || "")
      return
    }
    busy = true
    lastError = ""
    pendingAction = args[0] || ""
    syncProc.command = ["python3", "-u", root.scriptPath].concat(args)
    syncProc.running = true
    // The helper reads a line from stdin and we never close the pipe, so a
    // --stdin command must always get its newline — otherwise it blocks on a
    // read that never returns and the panel stays busy forever.
    if (stdinData || args.indexOf("--stdin") >= 0) {
      syncProc.write(String(stdinData || "") + "\n")
    }
  }

  function handleOutput(text) {
    busy = false
    var raw = String(text || "").trim()
    if (!raw) {
      lastError = "The sync helper returned no output."
      return
    }
    if (raw.length > 5 * 1024 * 1024) {
      lastError = "Sync response exceeded maximum buffer size limit (5MB)."
      return
    }
    var data
    try {
      data = JSON.parse(raw)
    } catch (e) {
      lastError = "Could not parse sync helper output."
      return
    }
    if (!data.ok) {
      lastError = String(data.error || "Sync failed.")
      if (data.both) activeTab = 1
      if (data.conflicts && data.conflicts.length > 0) {
        status = Object.assign({}, status, { conflicts: data.conflicts, sync_state: "conflicts", configured: true })
        activeTab = 1
      }
      return
    }
    lastMessage = String(data.message || "")
    if (data.connected)
      editingRepo = false
    if (data.status || data.configured === false || data.disconnected)
      applySnapshot(data)
    if (data.push_error)
      lastError = String(data.push_error)
    if (data.disconnected) {
      status = { configured: false, sync_state: "not-configured", plugin_version: (status && status.plugin_version) || "" }
      inspect = null
      diffFiles = []
      bothPicks = ({})
      activeTab = 0
    }
  }

  onOpenedChanged: {
    if (opened) {
      paletteFile.reload()
      confirmKind = ""
      lastError = ""
      openOnChanges = true
      refresh(true)
      Qt.callLater(function() { keyCatcher.forceActiveFocus() })
    }
  }

  Component.onCompleted: refresh(true)

  Timer {
    interval: 10 * 60 * 1000
    running: true
    repeat: true
    onTriggered: if (!root.busy) root.refresh(true)
  }

  Process {
    id: syncProc
    stdinEnabled: true
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        root.handleOutput(text)
        if (root.pendingArgs.length > 0) {
          var next = root.pendingArgs
          var nextStdin = root.pendingStdin
          root.pendingArgs = []
          root.pendingStdin = ""
          root.run(next, nextStdin)
        }
      }
    }
    stderr: StdioCollector { waitForEnd: true }
  }

  // Read on open, like the shell reads colors.toml at startup.
  FileView {
    id: paletteFile
    path: root.stateHome + "/omarchy/current/theme/colors.toml"
    watchChanges: false
    printErrors: false
    onLoaded: root.themePalette = Model.parsePalette(text())
    onLoadFailed: root.themePalette = ({})
  }

  Process {
    id: diffProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: root.storeBundleDiff(text)
    }
    stderr: StdioCollector { waitForEnd: true }
    // A helper that exited without output (failed to start, killed) must not
    // stall the queue: record the failure, then move on to the next diff.
    onRunningChanged: if (!running) Qt.callLater(root.diffProcStopped)
  }

  IpcHandler {
    target: "gladimdim.config-sync"
    function open(): void { root.open() }
    function close(): void { root.close() }
    function show(): void { root.open() }
    function hide(): void { root.close() }
    function toggle(): void { root.toggle() }
    function refresh(): string { root.refresh(true); return "ok" }
    function setTab(tab: int): void { root.activeTab = tab }
  }

  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "󰘿"
    tooltipText: configured
      ? ("Config Sync — " + Model.stateTitle(root.syncState) + " (Right Click to Refresh)")
      : "Config Sync — link your omarchy-config repo"
    onPressed: function(b) {
      if (b === Qt.RightButton) root.refresh(true)
      else root.toggle()
    }
  }

  Rectangle {
    visible: root.pending && !root.opened
    width: 7
    height: 7
    radius: 4
    color: root.stateColor
    border.width: 1
    border.color: root.bar ? root.bar.background : Color.background
    anchors.right: parent.right
    anchors.top: parent.top
    anchors.rightMargin: 1
    anchors.topMargin: 3
  }

  KeyboardPanel {
    id: panel
    anchorItem: button
    owner: root
    bar: root.bar
    open: root.opened
    focusTarget: keyCatcher
    // Normal, half the screen, or as large as the screen allows. The panel's
    // fitted* functions clamp to what the screen has room for.
    contentWidth: root.sizeMode === 0 ? panel.fittedContentWidth(Style.space(560))
      : root.sizeMode === 1 ? panel.fittedContentWidth(Math.max(Style.space(560), panel.screenW / 2))
      : panel.fittedContentWidth(100000)
    contentHeight: root.sizeMode === 0 ? panel.fittedContentHeight(Style.space(580)) : panel.fittedContentHeight(100000)

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      blocked: urlField.activeFocus || root.editingRepo || root.confirmKind !== ""

      onCloseRequested: {
        if (root.confirmKind !== "") root.confirmKind = ""
        else root.close()
      }
      onMoveRequested: function(dx, dy) {
        if (!root.configured) return
        if (dx !== 0) {
          var n = root.tabs.length
          root.activeTab = (root.activeTab + dx + n) % n
        }
      }
      onTextKey: function(t) {
        if (t === "r" || t === "R") root.refresh(true)
        else if (t === "a" || t === "A") root.requestApply()
        else if (t === "p" || t === "P") root.requestPublish()
        else if (t === "c" || t === "C") root.reviewChanges()
        else if (t === "f" || t === "F") root.sizeMode = (root.sizeMode + 1) % 3
        else if (t >= "1" && t <= String(root.tabs.length)) root.activeTab = parseInt(t) - 1
      }

      Column {
        id: mainCol
        anchors.fill: parent
        spacing: Style.space(10)

        Item {
          width: parent.width
          implicitHeight: Math.max(heroIcon.implicitHeight, heroInfo.implicitHeight, heroActions.implicitHeight)

          Text {
            id: heroIcon
            textFormat: Text.PlainText
            text: root.busy ? "󰦖" : "󰘿"
            color: root.stateColor
            font.family: root.fontFamily
            font.pixelSize: Style.font.display
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
          }

          Column {
            id: heroInfo
            anchors.left: heroIcon.right
            anchors.leftMargin: Style.space(12)
            anchors.right: heroActions.left
            anchors.rightMargin: Style.space(10)
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(2)

            Row {
              width: parent.width
              spacing: Style.space(6)

              Text {
                id: heroTitle
                textFormat: Text.PlainText
                text: root.configured ? Model.repoName(root.status.repo_url) : "Config Sync"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.title
                font.bold: true
                elide: Text.ElideRight
                width: Math.min(implicitWidth, parent.width - heroVersion.implicitWidth - parent.spacing)
              }

              Text {
                id: heroVersion
                textFormat: Text.PlainText
                text: root.status && root.status.plugin_version ? "v" + root.status.plugin_version : ""
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                anchors.baseline: heroTitle.baseline
              }
            }

            Text {
              textFormat: Text.PlainText
              text: root.busy
                ? (root.pendingAction === "connect" ? "Fetching and checking the repo…" : "Working…")
                : Model.stateTitle(root.syncState)
              color: root.stateColor
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              elide: Text.ElideRight
              width: parent.width
            }
          }

          Row {
            id: heroActions
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            spacing: Style.space(6)
            height: Math.max(btnRefresh.implicitHeight, btnEdit.implicitHeight, btnClose.implicitHeight)

            Button {
              id: btnSize
              visible: root.configured
              iconText: root.sizeMode === 2 ? "󰊔" : "󰊓"
              tooltipText: root.sizeMode === 0 ? "Half screen (f)" : root.sizeMode === 1 ? "Full screen (f)" : "Normal size (f)"
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              anchors.verticalCenter: parent.verticalCenter
              height: parent.height
              onClicked: root.sizeMode = (root.sizeMode + 1) % 3
            }

            Button {
              id: btnRefresh
              iconText: "󰑐"
              tooltipText: "Refresh (r)"
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              anchors.verticalCenter: parent.verticalCenter
              height: parent.height
              enabled: !root.busy
              onClicked: root.refresh(true)
            }

            Button {
              id: btnEdit
              visible: root.configured
              text: "Edit"
              tooltipText: "Use a different git repo"
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              anchors.verticalCenter: parent.verticalCenter
              height: parent.height
              enabled: !root.busy
              onClicked: root.startEditRepo()
            }

            Button {
              id: btnClose
              visible: root.configured
              iconText: "󰅖"
              tooltipText: "Unlink this repo"
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              anchors.verticalCenter: parent.verticalCenter
              height: parent.height
              enabled: !root.busy
              onClicked: root.confirmKind = "disconnect"
            }
          }
        }

        Text {
          visible: root.lastError !== ""
          width: parent.width
          textFormat: Text.PlainText
          text: root.lastError
          color: root.urgent
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.WordWrap
        }

        Text {
          visible: root.lastError === "" && root.lastMessage !== ""
          width: parent.width
          textFormat: Text.PlainText
          text: root.lastMessage
          color: root.accent
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.WordWrap
        }

        // ---------------- SETUP ----------------
        Flickable {
          visible: !root.configured
          width: parent.width
          height: Math.max(80, panel.contentHeight - mainCol.spacing * 4 - heroInfo.implicitHeight - Style.space(36))
          contentWidth: width
          contentHeight: setupCol.implicitHeight
          clip: true
          boundsBehavior: Flickable.StopAtBounds
          flickableDirection: Flickable.VerticalFlick
          ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }

          Column {
            id: setupCol
            width: parent.width
            spacing: Style.space(12)

            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: "First time: create a private GitHub repo for your Omarchy configs, then paste its URL here. The plugin will not make that repo public."
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
              wrapMode: Text.WordWrap
            }

            GuideStep {
              step: "1"
              title: "Create a private GitHub repo"
              body: "github.com/new → name it omarchy-config → visibility Private → leave README / .gitignore / license unchecked → Create repository. Private keeps shortcuts, hooks, and scripts off the public internet."
            }

            Row {
              spacing: Style.space(8)
              Button {
                text: "Open GitHub"
                iconText: "󰊤"
                foreground: root.foreground
                fontFamily: root.fontFamily
                bordered: true
                onClicked: Quickshell.execDetached(["xdg-open", "https://github.com/new"])
              }
              Button {
                text: "Copy gh auth login"
                tooltipText: "The plugin cannot ask for a GitHub password (that would freeze the bar). Paste this in a terminal, finish the browser login, then Connect."
                foreground: root.foreground
                fontFamily: root.fontFamily
                onClicked: {
                  Quickshell.execDetached(["wl-copy", "gh auth login"])
                  root.lastMessage = "Copied gh auth login — run it in a terminal, finish the browser login, then come back and Connect."
                }
              }
            }

            GuideStep {
              step: "2"
              title: "Paste the repo URL"
              body: "HTTPS (https://github.com/you/omarchy-config.git), SSH, or owner/repo. An empty private repo is what you want on the first machine. On the next machine, paste this same URL and Apply."
            }

            RepoUrlField {
              id: urlField
              width: parent.width
              placeholderText: "https://github.com/you/omarchy-config.git"
              text: root.repoUrlInput
              foreground: root.foreground
              font.family: root.fontFamily
              enabled: !root.busy
              onTextChanged: root.repoUrlInput = text
              onSubmitted: root.connectRepo()
              Keys.onEscapePressed: keyCatcher.forceActiveFocus()
            }

            Row {
              spacing: Style.space(8)
              Button {
                text: root.busy ? "Connecting…" : "Connect repo"
                iconText: "󰓦"
                foreground: root.foreground
                fontFamily: root.fontFamily
                enabled: !root.busy && String(root.repoUrlInput).trim() !== ""
                bordered: true
                onClicked: root.connectRepo()
              }
              Button {
                text: "Use this machine's clone"
                tooltipText: "If you already keep configs in ~/Github/omarchy-config"
                foreground: root.foreground
                fontFamily: root.fontFamily
                enabled: !root.busy
                onClicked: {
                  root.repoUrlInput = Quickshell.env("HOME") + "/Github/omarchy-config"
                  urlField.text = root.repoUrlInput
                }
              }
            }

            GuideStep {
              step: "3"
              title: "Review, then Seed repo"
              body: "Empty repo: the tabs show this machine. Seed repo pushes it to GitHub (still private). Next machine: Connect the same URL and press Apply. Display layout is skipped unless you opt in."
            }
          }
        }

        // ---------------- CONFIGURED TABS ----------------
        Row {
          id: tabRow
          visible: root.configured
          width: parent.width
          spacing: Style.space(4)
          readonly property real tabWidth: (width - spacing * (root.tabs.length - 1)) / root.tabs.length

          Repeater {
            model: root.tabs
            Button {
              required property var modelData
              required property int index
              width: tabRow.tabWidth
              iconText: modelData.icon
              text: modelData.name
              fontSize: Style.font.caption
              foreground: root.foreground
              fontFamily: root.fontFamily
              selected: root.activeTab === index
              bordered: true
              horizontalPadding: Style.space(2)
              verticalPadding: Style.space(5)
              onClicked: root.activeTab = index
            }
          }
        }

        PanelSeparator {
          visible: root.configured
          foreground: root.foreground
        }

        Flickable {
          id: scrollArea
          visible: root.configured
          width: parent.width
          height: Math.max(80, parent.height - y - Style.space(16))
          contentWidth: width
          contentHeight: loader.implicitHeight
          clip: true
          boundsBehavior: Flickable.StopAtBounds
          flickableDirection: Flickable.VerticalFlick
          ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }

          Loader {
            id: loader
            width: parent.width
            sourceComponent: {
              if (root.activeTab === 1) return tabChangesComp
              if (root.activeTab === 2) return tabConfigsComp
              return tabOverviewComp
            }
          }
        }
      }

      // Confirm overlay
      Rectangle {
        anchors.fill: parent
        visible: root.confirmKind !== ""
        color: Qt.rgba(0, 0, 0, 0.45)

        MouseArea { anchors.fill: parent; onClicked: root.confirmKind = "" }

        BorderSurface {
          anchors.centerIn: parent
          width: Math.min(parent.width - Style.space(24), Style.space(360))
          implicitHeight: confirmCol.implicitHeight + Style.space(28)
          color: Color.popups.background
          borderSpec: Border.flat(root.accent, Style.normalBorderWidth)
          radius: Style.cornerRadius
          padding: Style.space(16)

          MouseArea { anchors.fill: parent; onClicked: {} }

          Column {
            id: confirmCol
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            anchors.leftMargin: Style.space(16)
            anchors.rightMargin: Style.space(16)
            spacing: Style.space(12)

            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: root.confirmKind === "apply"
                ? "Apply the checked incoming shortcuts, plugins, and files onto this machine? A timestamped backup is written first."
                : root.confirmKind === "publish"
                  ? (root.syncState === "empty"
                    ? "Seed this private GitHub repo with the checked items from this machine, then push? Keep the repo private so shortcuts, hooks, and scripts are not public."
                    : "Copy the checked local shortcuts, plugins, and files into the repo, commit, and push?")
                  : root.confirmKind === "switch-repo"
                    ? "Point this machine at a different git repo? Local files are not deleted. The new repo is cloned and checked before anything is applied."
                    : root.confirmKind === "resync-repo"
                      ? "Make this machine match the git repo? Incoming plugins, shortcuts, theme, and configs overwrite local copies. A timestamped backup is written first. Extra files that exist only on this machine are left in place."
                      : root.confirmKind === "resync-local"
                        ? "Overwrite the git repo with this machine's config, then push?"
                        : "Unlink the config repo on this machine? Local files are left as they are."
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.body
              wrapMode: Text.WordWrap
            }

            Text {
              width: parent.width
              textFormat: Text.PlainText
              visible: root.confirmKind === "apply" || root.confirmKind === "publish"
              text: {
                var names = root.selectedRemovals(root.confirmKind)
                if (names.length === 0) return ""
                var where = root.confirmKind === "apply" ? "deleted from this machine" : "deleted from the repo"
                var head = names.length + (names.length === 1 ? " item" : " items") + " will be " + where + ":\n"
                return head + names.slice(0, 8).join(", ") + (names.length > 8 ? ", and " + (names.length - 8) + " more" : "")
              }
              color: root.urgent
              font.family: root.fontFamily
              font.pixelSize: Style.font.body
              wrapMode: Text.WordWrap
            }

            Row {
              spacing: Style.space(8)
              layoutDirection: Qt.RightToLeft
              width: parent.width

              Button {
                text: root.confirmKind === "disconnect" ? "Unlink" : (root.confirmKind === "switch-repo" ? "Switch repo" : (root.confirmKind === "resync-repo" ? "Take repo" : (root.confirmKind === "resync-local" ? "Take this machine" : (root.confirmKind === "publish" ? (root.syncState === "empty" ? "Seed & push" : "Publish") : "Apply"))))
                foreground: root.foreground
                fontFamily: root.fontFamily
                bordered: true
                onClicked: root.confirmCurrent()
              }
              Button {
                text: "Cancel"
                foreground: root.foreground
                fontFamily: root.fontFamily
                onClicked: root.confirmKind = ""
              }
            }
          }
        }
      }
    }
  }

  Component {
    id: tabOverviewComp
    Column {
      width: parent.width
      spacing: Style.space(12)

      Text {
        width: parent.width
        textFormat: Text.PlainText
        text: Model.stateHint(root.syncState, root.status)
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
      }

      Row {
        width: parent.width
        spacing: Style.space(8)
        readonly property real pillW: (width - spacing * 3) / 4

        QuickPill {
          width: parent.pillW
          icon: "󰌌"
          label: "Shortcuts"
          value: root.inspect && root.inspect.shortcuts ? String(root.inspect.shortcuts.length) : "—"
        }
        QuickPill {
          width: parent.pillW
          icon: "󰐱"
          label: "Plugins"
          value: root.inspect && root.inspect.plugins ? String(root.inspect.plugins.length) : "—"
        }
        QuickPill {
          width: parent.pillW
          icon: "󰅧"
          label: "Incoming"
          value: String(root.incomingCount)
          highlightColor: root.incomingCount > 0 ? root.accent : root.foreground
        }
        QuickPill {
          width: parent.pillW
          icon: "󰈸"
          label: "Outgoing"
          value: String(root.outgoingCount)
          highlightColor: root.outgoingCount > 0 ? root.accent : root.foreground
        }
      }

      // First push. The generic action row below is hidden in this state so
      // there is exactly one obvious thing to press.
      CardBox {
        visible: root.syncState === "empty"
        border.width: 2
        border.color: root.accent

        GuideStep {
          step: "✓"
          title: "Repo linked"
          body: Model.repoName(root.status && root.status.repo_url) + " is connected and empty. Nothing has been pushed yet."
        }
        GuideStep {
          step: "2"
          title: "Check what goes up"
          body: root.outgoingPicked + " of " + root.outgoingCount + " items from this machine are ticked. Review list shows them. Display layout stays local unless you opt in."
        }
        GuideStep {
          step: "3"
          title: "Seed the repo"
          body: "Pushes the ticked items as the first commit. The repo stays private. On your next machine: Connect the same URL, then Apply."
        }
        Row {
          spacing: Style.space(8)
          Button {
            text: "Seed repo (" + root.outgoingPicked + " items)"
            iconText: "󰓂"
            tooltipText: "Push this machine's ticked items as the repo's first commit (p)"
            foreground: root.foreground
            fontFamily: root.fontFamily
            bordered: true
            selected: true
            enabled: !root.busy
            onClicked: root.requestPublish()
          }
          Button {
            text: "Review list"
            iconText: "󰦓"
            tooltipText: "Tick or untick items before seeding (c)"
            foreground: root.foreground
            fontFamily: root.fontFamily
            onClicked: root.reviewChanges()
          }
        }
      }

      Row {
        visible: root.syncState !== "empty"
        spacing: Style.space(8)

        Button {
          visible: root.syncState === "diverged" || root.syncState === "conflicts" || (root.incomingFiles.length + root.incomingBundles.length + root.incomingAddedShortcuts.length + root.incomingChangedShortcuts.length > 0 && root.localFiles.length + root.localBundles.length + root.localAddedShortcuts.length + root.localChangedShortcuts.length > 0)
          text: "Resync from repo"
          iconText: "󰁨"
          tooltipText: "Make this machine match the git repo. A backup is written first."
          foreground: root.foreground
          fontFamily: root.fontFamily
          bordered: true
          enabled: !root.busy
          onClicked: root.confirmKind = "resync-repo"
        }
        Button {
          visible: root.hasReviewable
          text: "Review Changes"
          iconText: "󰦓"
          tooltipText: "Cherry-pick shortcuts, plugins, and files (c)"
          foreground: root.foreground
          fontFamily: root.fontFamily
          bordered: true
          onClicked: root.reviewChanges()
        }
        Button {
          visible: root.syncState !== "empty"
          text: "Apply"
          iconText: "󰁨"
          tooltipText: "Apply checked incoming items (a)"
          foreground: root.foreground
          fontFamily: root.fontFamily
          bordered: true
          enabled: !root.busy
          onClicked: root.requestApply()
        }
        Button {
          text: "Publish"
          iconText: "󰓂"
          tooltipText: "Publish checked local items (p)"
          foreground: root.foreground
          fontFamily: root.fontFamily
          bordered: true
          enabled: !root.busy
          onClicked: root.requestPublish()
        }
        Button {
          visible: root.status && Number(root.status.behind || 0) > 0
          text: "Pull"
          iconText: "󰁅"
          tooltipText: "Merge the commits origin has into the local clone"
          foreground: root.foreground
          fontFamily: root.fontFamily
          bordered: true
          enabled: !root.busy
          onClicked: root.pullRemote()
        }
      }

      CardBox {
        Column {
          width: parent.width
          spacing: Style.space(6)

          Item {
            width: parent.width
            implicitHeight: Math.max(remoteLabel.implicitHeight, remoteVal.implicitHeight, editRepoBtn.implicitHeight)
            visible: !root.editingRepo

            Text {
              id: remoteLabel
              textFormat: Text.PlainText
              text: "Remote"
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
              anchors.left: parent.left
              anchors.verticalCenter: parent.verticalCenter
              width: Math.min(Style.space(140), parent.width * 0.28)
            }
            Text {
              id: remoteVal
              textFormat: Text.PlainText
              text: String(root.status.repo_url || "—")
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
              elide: Text.ElideMiddle
              anchors.left: remoteLabel.right
              anchors.leftMargin: Style.space(8)
              anchors.right: editRepoBtn.left
              anchors.rightMargin: Style.space(8)
              anchors.verticalCenter: parent.verticalCenter
            }
            Button {
              id: editRepoBtn
              text: "Edit"
              tooltipText: "Use a different git repo"
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              enabled: !root.busy
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              onClicked: root.startEditRepo()
            }
          }

          Column {
            visible: root.editingRepo
            width: parent.width
            spacing: Style.space(8)
            onVisibleChanged: if (visible) repoEditField.forceActiveFocus()

            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: "Git repo"
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
            }
            RepoUrlField {
              id: repoEditField
              width: parent.width
              placeholderText: "https://github.com/you/omarchy-config.git"
              text: root.repoUrlInput
              foreground: root.foreground
              font.family: root.fontFamily
              enabled: !root.busy
              onTextChanged: root.repoUrlInput = text
              onSubmitted: root.saveEditRepo()
            }
            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: "HTTPS, SSH, owner/repo, or a local path. Empty private repos can be seeded from this machine."
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }
            Row {
              spacing: Style.space(8)
              Button {
                text: root.busy ? "Switching…" : "Save"
                bordered: true
                foreground: root.foreground
                fontFamily: root.fontFamily
                enabled: !root.busy && String(root.repoUrlInput).trim() !== ""
                onClicked: root.saveEditRepo()
              }
              Button {
                text: "Cancel"
                foreground: root.foreground
                fontFamily: root.fontFamily
                enabled: !root.busy
                onClicked: root.cancelEditRepo()
              }
            }
          }
        }
        TablePair { label: "Branch"; value: String((root.status.branch || "—") + (root.status.head ? " @ " + root.status.head : "")) }
        TablePair { label: "Ahead / behind"; value: String(root.status.ahead || 0) + " / " + String(root.status.behind || 0) }
        TablePair { label: "Last apply"; value: Model.relativeAgo(root.status.last_apply_at) }
        TablePair { label: "Last publish"; value: Model.relativeAgo(root.status.last_publish_at) }
        TablePair { label: "Plugin"; value: "config-sync " + String((root.status && root.status.plugin_version) || "") }
        TablePair {
          label: "Theme"
          value: {
            if (!root.inspect || !root.inspect.theme) return "—"
            var t = root.inspect.theme
            var name = t.display || t.slug || "—"
            return t.custom ? (name + " (custom overlay)") : name
          }
        }
        TablePair { label: "Bar position"; value: root.inspect && root.inspect.bar ? String(root.inspect.bar.position || "—") : "—" }
        TablePair {
          label: "Idle lock"
          value: root.inspect && root.inspect.idle && root.inspect.idle.lock
            ? (Number(root.inspect.idle.lock) / 60) + " min"
            : "—"
        }
      }

      Text {
        visible: !!(root.status && root.status.fetch_error)
        width: parent.width
        textFormat: Text.PlainText
        text: "Fetch: " + root.status.fetch_error
        color: root.urgent
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        wrapMode: Text.WordWrap
      }

      Column {
        visible: root.hasReviewable
        width: parent.width
        spacing: Style.space(10)

        PanelSeparator { foreground: root.foreground }

        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: "Incoming is from git (Apply). Outgoing is this machine (Publish). Press a group to expand and tick each item."
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
          wrapMode: Text.WordWrap
        }

        ChangeSection {
          title: "Incoming"
          subtitle: "From the repo — Apply"
          mixed: true
          files: root.incomingItems
        }
        ChangeSection {
          title: "Outgoing"
          subtitle: "This machine — Publish"
          mixed: true
          files: root.outgoingItems
        }
        ChangeSection {
          title: "Both sides"
          subtitle: "Pick Keep local, Take repo, or Merge on each row"
          mixed: true
          files: root.bothItems
          bulkPickable: false
        }
      }
    }
  }

  Component {
    id: tabChangesComp
    Column {
      width: parent.width
      spacing: Style.space(12)

      Text {
        width: parent.width
        textFormat: Text.PlainText
        text: root.showingHidden
          ? "Hidden changes are ignored during sync. Press Unhide on any item to restore it."
          : "Incoming is from git (Apply). Outgoing is this machine (Publish). Groups start collapsed — press one to tick each item. On = sync that row, Off = leave it alone."
        color: root.foreground
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
      }

      Text {
        visible: !root.showingHidden && root.unresolvedBoth > 0
        width: parent.width
        textFormat: Text.PlainText
        text: "Checked items that changed on both sides still need Keep local, Take repo, or Merge."
        color: root.urgent
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
      }

      Row {
        spacing: Style.space(6)
        Button {
          text: "Select incoming"
          fontSize: Style.font.caption
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.bulkPick("in")
        }
        Button {
          text: "Select local"
          fontSize: Style.font.caption
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.bulkPick("out")
        }
        Button {
          text: "Select all"
          fontSize: Style.font.caption
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.bulkPick("all")
        }
        Button {
          text: "Clear"
          fontSize: Style.font.caption
          foreground: root.foreground
          fontFamily: root.fontFamily
          onClicked: root.bulkPick("none")
        }
        Button {
          text: root.showingHidden ? "Active changes" : ("Hidden (" + root.hiddenCount + ")")
          iconText: root.showingHidden ? "󰦓" : "󰈉"
          fontSize: Style.font.caption
          foreground: root.foreground
          fontFamily: root.fontFamily
          selected: root.showingHidden
          bordered: true
          onClicked: root.showingHidden = !root.showingHidden
        }
      }

      Text {
        visible: !root.showingHidden && root.syncState === "empty"
        width: parent.width
        textFormat: Text.PlainText
        text: "First push: every ticked item under Outgoing becomes the repo's first commit. Untick anything you do not want on GitHub, then Seed repo."
        color: root.accent
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
      }

      Row {
        visible: !root.showingHidden
        spacing: Style.space(8)
        Button {
          visible: root.syncState !== "empty"
          text: "Apply selected"
          iconText: "󰁨"
          foreground: root.foreground
          fontFamily: root.fontFamily
          bordered: true
          enabled: !root.busy
          onClicked: root.requestApply()
        }
        Button {
          text: root.syncState === "empty" ? ("Seed repo (" + root.outgoingPicked + " items)") : "Publish selected"
          iconText: "󰓂"
          foreground: root.foreground
          fontFamily: root.fontFamily
          bordered: true
          enabled: !root.busy
          onClicked: root.requestPublish()
        }
      }

      Toggle {
        visible: !root.showingHidden
        width: parent.width
        label: "Include machine-local files"
        description: "Display layout (hypr/monitors.lua) and extra paths listed in .omarchy-config.json machine_local stay on this machine unless enabled here."
        checked: root.includeMachine
        foreground: root.foreground
        accent: root.accent
        fontFamily: root.fontFamily
        titleSize: Style.font.body
        descriptionSize: Style.font.caption
        onClicked: {
          root.includeMachine = !root.includeMachine
          Qt.callLater(function() { root.seedPicks() })
        }
      }

      Column {
        visible: !root.showingHidden && root.conflictFiles.length > 0
        width: parent.width
        spacing: Style.space(6)
        PanelSectionHeader { text: "GIT CONFLICTS"; foreground: root.foreground; fontFamily: root.fontFamily }
        Repeater {
          model: root.conflictFiles
          FileRow {
            required property var modelData
            width: parent.width
            pathLabel: String(modelData)
            summary: "Unmerged path"
            statusLabel: "Conflict"
            extra: conflictButtons
            property Component conflictButtons: Row {
              spacing: Style.space(4)
              Button {
                text: "Keep local"
                fontSize: Style.font.caption
                foreground: root.foreground
                fontFamily: root.fontFamily
                onClicked: root.resolveConflict(String(modelData), "ours")
              }
              Button {
                text: "Take incoming"
                fontSize: Style.font.caption
                foreground: root.foreground
                fontFamily: root.fontFamily
                onClicked: root.resolveConflict(String(modelData), "theirs")
              }
            }
          }
        }
      }

      // A clone stuck behind origin: say so here, where the rows are read, and
      // name the file that blocks it. Already-pushed files are not listed.
      Rectangle {
        visible: !root.showingHidden && root.syncState === "stale"
        width: parent.width
        implicitHeight: staleText.implicitHeight + Style.space(16)
        radius: Style.cornerRadius
        color: Qt.rgba(root.urgent.r, root.urgent.g, root.urgent.b, 0.12)
        border.width: 1
        border.color: root.urgent
        Text {
          id: staleText
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          anchors.margins: Style.space(10)
          textFormat: Text.PlainText
          text: Model.stateHint("stale", root.status)
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          wrapMode: Text.WordWrap
        }
      }

      ChangeSection {
        visible: !root.showingHidden && root.incomingItems.length > 0
        title: "Incoming"
        subtitle: "From the repo — Apply"
        mixed: true
        files: root.incomingItems
      }
      ChangeSection {
        visible: !root.showingHidden && root.outgoingItems.length > 0
        title: "Outgoing"
        subtitle: "This machine — Publish"
        mixed: true
        files: root.outgoingItems
      }
      ChangeSection {
        visible: !root.showingHidden && root.bothItems.length > 0
        title: "Both sides"
        subtitle: "Pick Keep local, Take repo, or Merge on each row"
        mixed: true
        files: root.bothItems
        bulkPickable: false
      }

      Column {
        visible: !root.showingHidden && !root.hasReviewable
        width: parent.width
        spacing: Style.space(8)
        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: root.hiddenCount > 0
            ? ("No active config differences (" + root.hiddenCount + " ignored).")
            : (root.syncState === "stale"
              ? "Nothing else to review until the repo copy catches up with origin."
              : "No portable config differences. This machine matches the repo.")
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          horizontalAlignment: Text.AlignHCenter
        }
        Button {
          visible: root.hiddenCount > 0
          text: "Check ignored syncs (" + root.hiddenCount + ")"
          iconText: "󰈉"
          foreground: root.foreground
          fontFamily: root.fontFamily
          fontSize: Style.font.caption
          bordered: true
          anchors.horizontalCenter: parent.horizontalCenter
          onClicked: root.showingHidden = true
        }
      }

      Column {
        visible: root.showingHidden
        width: parent.width
        spacing: Style.space(8)

        Row {
          width: parent.width
          spacing: Style.space(8)

          Item {
            width: parent.width - unhideAllBtn.width - parent.spacing
            implicitHeight: hiddenDescCol.implicitHeight
            anchors.verticalCenter: parent.verticalCenter
            Column {
              id: hiddenDescCol
              width: parent.width
              spacing: 2
              Text {
                textFormat: Text.PlainText
                text: "HIDDEN SYNCS (" + root.hiddenCount + ")"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
              }
              Text {
                width: parent.width
                textFormat: Text.PlainText
                text: "These changes are ignored and will not sync."
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }
            }
          }

          Button {
            id: unhideAllBtn
            text: "Unhide all"
            iconText: "󰈈"
            fontSize: Style.font.caption
            foreground: root.foreground
            fontFamily: root.fontFamily
            enabled: !root.busy && root.hiddenCount > 0
            bordered: true
            anchors.verticalCenter: parent.verticalCenter
            onClicked: root.unhideAll()
          }
        }

        Text {
          visible: root.hiddenCount === 0
          width: parent.width
          textFormat: Text.PlainText
          text: "No hidden changes. Click 'Hide' on any incoming or outgoing change to ignore it."
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
          horizontalAlignment: Text.AlignHCenter
        }

        Repeater {
          model: root.hiddenItems
          Rectangle {
            id: hiddenRowBox
            required property var modelData
            width: parent.width
            implicitHeight: hiddenRowStack.implicitHeight + Style.space(16)
            radius: Style.cornerRadius
            color: root.cardBg
            border.width: 1
            border.color: root.cardBorder

            Column {
              id: hiddenRowStack
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              anchors.leftMargin: Style.space(10)
              anchors.rightMargin: Style.space(10)
              spacing: Style.space(6)

              Row {
                id: hiddenRowInner
                width: parent.width
                spacing: Style.space(10)

                Column {
                  width: parent.width - unhideRowBtn.width - parent.spacing
                  spacing: 2
                  anchors.verticalCenter: parent.verticalCenter

                  Text {
                    width: parent.width
                    textFormat: Text.PlainText
                    text: (hiddenRowBox.modelData.typeLabel ? hiddenRowBox.modelData.typeLabel + "  ·  " : "") + hiddenRowBox.modelData.label
                    color: root.foreground
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.body
                    font.bold: true
                    wrapMode: Text.WordWrap
                  }
                  Text {
                    width: parent.width
                    textFormat: Text.PlainText
                    text: {
                      var st = Model.fileStatusLabel(hiddenRowBox.modelData.status, hiddenRowBox.modelData.removal)
                      var sum = String(hiddenRowBox.modelData.summary || "")
                      return (st ? st + " · " : "") + sum + " · Ignored"
                    }
                    color: root.dim
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.caption
                    wrapMode: Text.WordWrap
                  }
                }

                Button {
                  id: unhideRowBtn
                  text: "Unhide"
                  iconText: "󰈈"
                  bordered: true
                  foreground: root.foreground
                  fontFamily: root.fontFamily
                  fontSize: Style.font.caption
                  anchors.verticalCenter: parent.verticalCenter
                  enabled: !root.busy
                  onClicked: root.unhideItem(hiddenRowBox.modelData.kind, hiddenRowBox.modelData.itemId)
                }
              }

              // Hiding a row does not make the two sides the same: its diff stays readable.
              RowDiff {
                width: parent.width
                item: hiddenRowBox.modelData
              }
            }
          }
        }
      }
    }
  }

  Component {
    id: shortcutsExtraComp
    Column {
      width: parent.width
      spacing: Style.space(6)
      PanelSectionHeader { text: "KEYBOARD BINDINGS (" + (root.inspect && root.inspect.shortcuts ? root.inspect.shortcuts.length : 0) + ")"; foreground: root.foreground; fontFamily: root.fontFamily }
      Text {
        textFormat: Text.PlainText
        visible: !root.inspect || !root.inspect.shortcuts || root.inspect.shortcuts.length === 0
        text: "No o.bind() shortcuts found in hypr/bindings.lua."
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
      }
      Repeater {
        model: root.inspect && root.inspect.shortcuts ? root.inspect.shortcuts : []
        CardBox {
          required property var modelData
          Row {
            width: parent.width
            spacing: Style.space(8)
            Text {
              textFormat: Text.PlainText
              text: modelData.keys
              color: root.accent
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
              font.bold: true
              width: parent.width * 0.42
              wrapMode: Text.WordWrap
            }
            Text {
              textFormat: Text.PlainText
              text: modelData.label
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.bodySmall
              width: parent.width * 0.38
              wrapMode: Text.WordWrap
            }
            Row {
              spacing: Style.space(4)
              anchors.verticalCenter: parent.verticalCenter
              Rectangle {
                width: Style.space(30)
                height: Style.space(28)
                radius: Style.cornerRadius > 0 ? Style.space(4) : 0
                color: scFmMa.containsMouse ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.22) : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.06)
                border.width: 1
                border.color: scFmMa.containsMouse ? root.accent : root.cardBorder
                Text {
                  anchors.centerIn: parent
                  textFormat: Text.PlainText
                  text: "󰉋"
                  color: scFmMa.containsMouse ? root.accent : root.foreground
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.bodySmall
                }
                MouseArea {
                  id: scFmMa
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.openFile("hypr/bindings.lua", "", "")
                }

                PanelToolTip {
                  visible: scFmMa.containsMouse
                  text: "Open file location"
                }
              }
              Rectangle {
                width: Style.space(30)
                height: Style.space(28)
                radius: Style.cornerRadius > 0 ? Style.space(4) : 0
                color: scTermMa.containsMouse ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.22) : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.06)
                border.width: 1
                border.color: scTermMa.containsMouse ? root.accent : root.cardBorder
                Text {
                  anchors.centerIn: parent
                  textFormat: Text.PlainText
                  text: "󰞷"
                  color: scTermMa.containsMouse ? root.accent : root.foreground
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.bodySmall
                }
                MouseArea {
                  id: scTermMa
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.openTerminal("hypr/bindings.lua", "", "")
                }

                PanelToolTip {
                  visible: scTermMa.containsMouse
                  text: "Open in terminal"
                }
              }
            }
          }
        }
      }
    }
  }

  Component {
    id: pluginsExtraComp
    Column {
      width: parent.width
      spacing: Style.space(6)
      PanelSectionHeader { text: "INSTALLED PLUGINS (" + (root.inspect && root.inspect.plugins ? root.inspect.plugins.length : 0) + ")"; foreground: root.foreground; fontFamily: root.fontFamily }
      Text {
        textFormat: Text.PlainText
        visible: !root.inspect || !root.inspect.plugins || root.inspect.plugins.length === 0
        text: "No extra plugins in plugins/."
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
      }
      Repeater {
        model: root.inspect && root.inspect.plugins ? root.inspect.plugins : []
        CardBox {
          required property var modelData
          Column {
            width: parent.width
            spacing: Style.space(4)
            Row {
              width: parent.width
              spacing: Style.space(8)
              Text {
                textFormat: Text.PlainText
                text: modelData.name || modelData.id
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
                font.bold: true
                elide: Text.ElideRight
                width: parent.width - ver.implicitWidth - Style.space(74)
              }
              Text {
                id: ver
                textFormat: Text.PlainText
                text: modelData.version || ""
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                anchors.verticalCenter: parent.verticalCenter
              }
              Row {
                spacing: Style.space(4)
                anchors.verticalCenter: parent.verticalCenter
                Rectangle {
                  width: Style.space(30)
                  height: Style.space(28)
                  radius: Style.cornerRadius > 0 ? Style.space(4) : 0
                  color: plFmMa.containsMouse ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.22) : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.06)
                  border.width: 1
                  border.color: plFmMa.containsMouse ? root.accent : root.cardBorder
                  Text {
                    anchors.centerIn: parent
                    textFormat: Text.PlainText
                    text: "󰉋"
                    color: plFmMa.containsMouse ? root.accent : root.foreground
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.bodySmall
                  }
                  MouseArea {
                    id: plFmMa
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.openFile("plugins/" + modelData.id, "", "")
                  }

                  PanelToolTip {
                    visible: plFmMa.containsMouse
                    text: "Open file location"
                  }
                }
                Rectangle {
                  width: Style.space(30)
                  height: Style.space(28)
                  radius: Style.cornerRadius > 0 ? Style.space(4) : 0
                  color: plTermMa.containsMouse ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.22) : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.06)
                  border.width: 1
                  border.color: plTermMa.containsMouse ? root.accent : root.cardBorder
                  Text {
                    anchors.centerIn: parent
                    textFormat: Text.PlainText
                    text: "󰞷"
                    color: plTermMa.containsMouse ? root.accent : root.foreground
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.bodySmall
                  }
                  MouseArea {
                    id: plTermMa
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.openTerminal("plugins/" + modelData.id, "", "")
                  }

                  PanelToolTip {
                    visible: plTermMa.containsMouse
                    text: "Open in terminal"
                  }
                }
              }
            }
            Text {
              visible: String(modelData.description || "") !== ""
              width: parent.width
              textFormat: Text.PlainText
              text: modelData.description
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WordWrap
            }
            Text {
              width: parent.width
              textFormat: Text.PlainText
              text: modelData.id + (modelData.git && modelData.source ? "  ·  git: " + modelData.source : "")
                + (modelData.git && !modelData.installed ? "  ·  not installed here" : "")
              color: root.dim
              font.family: root.fontFamily
              font.pixelSize: Style.font.caption
              wrapMode: Text.WrapAnywhere
            }
            Button {
              visible: !!modelData.git && !modelData.installed && String(modelData.source || "") !== ""
              text: "Install"
              iconText: "󰏗"
              tooltipText: "Open Omarchy's plugin installer in a terminal"
              bordered: true
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              enabled: !root.busy
              onClicked: root.runPluginAction("install", String(modelData.id))
            }
          }
        }
      }

      PanelSectionHeader {
        visible: root.inspect && root.inspect.bar
        text: "BAR LAYOUT"
        foreground: root.foreground
        fontFamily: root.fontFamily
      }
      Repeater {
        model: ["left", "center", "right"]
        Column {
          required property var modelData
          width: parent.width
          spacing: Style.space(4)
          visible: root.inspect && root.inspect.bar && root.inspect.bar.widgets && (root.inspect.bar.widgets[modelData] || []).length > 0
          Text {
            textFormat: Text.PlainText
            text: modelData.toUpperCase()
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            font.bold: true
          }
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: root.inspect && root.inspect.bar && root.inspect.bar.widgets ? (root.inspect.bar.widgets[modelData] || []).join("  ·  ") : ""
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
            wrapMode: Text.WordWrap
          }
        }
      }
    }
  }

  Component {
    id: hooksExtraComp
    Column {
      width: parent.width
      spacing: Style.space(6)
      PanelSectionHeader { text: "HOOKS (" + (root.inspect && root.inspect.hooks ? root.inspect.hooks.length : 0) + ")"; foreground: root.foreground; fontFamily: root.fontFamily }
      Text {
        textFormat: Text.PlainText
        visible: !root.inspect || !root.inspect.hooks || root.inspect.hooks.length === 0
        text: "No event hooks in omarchy/hooks/."
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
      }
      Repeater {
        model: root.inspect && root.inspect.hooks ? root.inspect.hooks : []
        FileRow {
          required property var modelData
          width: parent.width
          pathLabel: modelData.event + "/" + modelData.name
          localPath: "~/.config/omarchy/hooks/" + modelData.event + ".d/" + modelData.name
          summary: modelData.sample ? "Sample hook script" : "Active hook script"
          statusLabel: modelData.sample ? "Sample" : "Hook"
        }
      }
    }
  }

  Component {
    id: binsExtraComp
    Column {
      width: parent.width
      spacing: Style.space(6)
      PanelSectionHeader { text: "HELPER SCRIPTS (" + (root.inspect && root.inspect.bins ? root.inspect.bins.length : 0) + ")"; foreground: root.foreground; fontFamily: root.fontFamily }
      Text {
        textFormat: Text.PlainText
        visible: !root.inspect || !root.inspect.bins || root.inspect.bins.length === 0
        text: "No scripts in bin/."
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
      }
      Repeater {
        model: root.inspect && root.inspect.bins ? root.inspect.bins : []
        FileRow {
          required property var modelData
          width: parent.width
          pathLabel: "bin/" + String(modelData)
          localPath: "~/.local/bin/" + String(modelData)
          summary: "Custom script in ~/.local/bin/"
          statusLabel: "Script"
        }
      }
    }
  }

  Component {
    id: tabConfigsComp
    Column {
      width: parent.width
      spacing: Style.space(12)

      Text {
        width: parent.width
        textFormat: Text.PlainText
        text: "All configuration areas tracked by the repo and this machine, grouped by category. Press any category to review changes and inspect settings."
        color: root.foreground
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        wrapMode: Text.WordWrap
      }

      CategorySection {
        categoryId: "shortcuts"
        iconText: "󰌌"
        title: "Shortcuts"
        subtitle: "Keyboard shortcuts (hypr/bindings.lua)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "shortcuts")
        files: Model.filesForCategory(root.diffFiles, "shortcuts")
        inspectItems: root.inspect ? root.inspect.shortcuts : []
        extraContent: shortcutsExtraComp
      }

      CategorySection {
        categoryId: "theme"
        iconText: "󰏘"
        title: "Theme"
        subtitle: "Selected theme & custom theme styles (omarchy/theme.name)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "theme")
        files: Model.filesForCategory(root.diffFiles, "theme")
      }

      CategorySection {
        categoryId: "plugins"
        iconText: "󰐱"
        title: "Plugins & Bar"
        subtitle: "Shell plugins, widgets & bar layout (plugins/)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "plugins")
        files: Model.filesForCategory(root.diffFiles, "plugins")
        inspectItems: root.inspect ? root.inspect.plugins : []
        extraContent: pluginsExtraComp
      }

      CategorySection {
        categoryId: "displays"
        iconText: "󰍹"
        title: "Displays & Monitors"
        subtitle: "Display layout & monitor rules (hypr/monitors.lua)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "displays")
        files: Model.filesForCategory(root.diffFiles, "displays")
      }

      CategorySection {
        categoryId: "hyprland"
        iconText: "󰒓"
        title: "Hyprland Configs"
        subtitle: "Gaps, animations, window rules, input, autostart (hypr/)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "hyprland")
        files: Model.filesForCategory(root.diffFiles, "hyprland")
      }

      CategorySection {
        categoryId: "shell"
        iconText: "󰘿"
        title: "Shell & Bar"
        subtitle: "Bar layout, widgets, and idle settings (omarchy/shell.json)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "shell")
        files: Model.filesForCategory(root.diffFiles, "shell")
      }

      CategorySection {
        categoryId: "terminals"
        iconText: "󰞷"
        title: "Terminals"
        subtitle: "Alacritty, Foot, Ghostty, and Kitty configs (terminals/)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "terminals")
        files: Model.filesForCategory(root.diffFiles, "terminals")
      }

      CategorySection {
        categoryId: "hooks"
        iconText: "󰓢"
        title: "Hooks"
        subtitle: "Event automation scripts (omarchy/hooks/)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "hooks")
        files: Model.filesForCategory(root.diffFiles, "hooks")
        inspectItems: root.inspect ? root.inspect.hooks : []
        extraContent: hooksExtraComp
      }

      CategorySection {
        categoryId: "scripts"
        iconText: "󰲋"
        title: "Helper Scripts"
        subtitle: "Custom scripts in ~/.local/bin/ (bin/)"
        changeItems: Model.itemsForCategory(root.allReviewItems, "scripts")
        files: Model.filesForCategory(root.diffFiles, "scripts")
        inspectItems: root.inspect ? root.inspect.bins : []
        extraContent: binsExtraComp
      }

      CategorySection {
        categoryId: "other"
        iconText: "󰉋"
        title: "Other Configs"
        subtitle: "Additional tracked configuration files"
        changeItems: Model.itemsForCategory(root.allReviewItems, "other")
        files: Model.filesForCategory(root.diffFiles, "other")
      }
    }
  }

  // A field Qt may edit is a field Qt reads the Wayland clipboard for, inside
  // the shell: when pasting, and on its own whenever the clipboard changes, to
  // know whether Paste applies. Either read lasts as long and grows as large
  // as the program owning the clipboard cares to make it. So the field is
  // read-only to Qt, which then leaves the clipboard alone, and editing is
  // done here: typing, Backspace, Delete, Enter, cut, and a paste that goes
  // through a child process bounded by `timeout` and `head`. Moving,
  // selecting, and copying are still Qt's.
  component RepoUrlField: TextField {
    id: field
    signal submitted()

    readOnly: true
    cursorVisible: activeFocus
    ContextMenu.menu: null

    function edit(start, end, insert) {
      var next = Model.spliceText(text, start, end, insert, Model.REPO_URL_LIMIT)
      text = next.text
      cursorPosition = next.cursor
    }

    Keys.onPressed: function(event) {
      if (!field.enabled) return
      var from = selectionStart
      var to = selectionEnd
      if (event.matches(StandardKey.Paste)
          || (event.key === Qt.Key_Insert && (event.modifiers & Qt.ShiftModifier))) {
        if (!clipboardReader.running) clipboardReader.running = true
      } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
        field.submitted()
      } else if (event.key === Qt.Key_Backspace) {
        edit(from === to ? from - 1 : from, to, "")
      } else if (event.key === Qt.Key_Delete) {
        edit(from, from === to ? to + 1 : to, "")
      } else if (event.matches(StandardKey.Cut)) {
        copy()
        edit(from, to, "")
      } else if (event.text !== "" && !/[\u0000-\u001f\u007f]/.test(event.text)
                 && !(event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))) {
        edit(from, to, event.text)
      } else {
        return
      }
      event.accepted = true
    }

    // Middle-click (primary selection paste) and right-click (context menu)
    // stay away from Qt's clipboard path.
    MouseArea {
      anchors.fill: parent
      acceptedButtons: Qt.MiddleButton | Qt.RightButton
      onPressed: field.forceActiveFocus()
    }

    Process {
      id: clipboardReader
      command: ["timeout", "-k", "1", "2", "sh", "-c", "wl-paste --no-newline --type text 2>/dev/null | head -c " + Model.REPO_URL_LIMIT]
      stdout: StdioCollector {
        waitForEnd: true
        onStreamFinished: {
          var pasted = String(text || "").trim()
          if (pasted !== "" && field.enabled && field.visible)
            field.edit(field.selectionStart, field.selectionEnd, pasted)
        }
      }
    }
  }

  component GuideStep: Row {
    property string step: ""
    property string title: ""
    property string body: ""
    width: parent ? parent.width : 100
    spacing: Style.space(10)

    Rectangle {
      width: Style.space(22)
      height: Style.space(22)
      radius: width / 2
      color: Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.18)
      anchors.top: parent.top
      Text {
        textFormat: Text.PlainText
        anchors.centerIn: parent
        text: step
        color: root.accent
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        font.bold: true
      }
    }

    Column {
      width: parent.width - Style.space(32)
      spacing: Style.space(3)
      Text {
        width: parent.width
        textFormat: Text.PlainText
        text: title
        color: root.foreground
        font.family: root.fontFamily
        font.pixelSize: Style.font.bodySmall
        font.bold: true
        wrapMode: Text.WordWrap
      }
      Text {
        width: parent.width
        textFormat: Text.PlainText
        text: body
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        wrapMode: Text.WordWrap
      }
    }
  }

  component CategorySection: Column {
    id: catRoot
    property string categoryId: ""
    property string iconText: "󰒓"
    property string title: ""
    property string subtitle: ""
    property var changeItems: []
    property var files: []
    property var inspectItems: []
    property bool expanded: false
    property Component extraContent: null

    readonly property int totalCount: changeItems.length + files.length + (inspectItems ? inspectItems.length : 0)
    width: parent ? parent.width : 100
    spacing: Style.space(8)
    visible: totalCount > 0

    Rectangle {
      width: parent.width
      implicitHeight: catHeaderInner.implicitHeight + Style.space(14)
      radius: Style.cornerRadius
      color: catHeaderMa.containsMouse || catRoot.expanded
        ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.12)
        : root.cardBg
      border.width: catRoot.expanded ? 2 : 1
      border.color: catRoot.expanded ? root.accent : root.cardBorder

      Row {
        id: catHeaderInner
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        anchors.leftMargin: Style.space(12)
        anchors.rightMargin: Style.space(12)
        spacing: Style.space(10)

        Text {
          textFormat: Text.PlainText
          text: catRoot.expanded ? "▼" : "▶"
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          font.bold: true
          anchors.verticalCenter: parent.verticalCenter
          width: Style.space(16)
        }

        Text {
          textFormat: Text.PlainText
          text: catRoot.iconText
          color: root.accent
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodyLarge
          anchors.verticalCenter: parent.verticalCenter
        }

        Column {
          width: parent.width - Style.space(16) - Style.space(24) - catCountCol.width - parent.spacing * 3
          spacing: 2
          anchors.verticalCenter: parent.verticalCenter
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: catRoot.title
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: true
            elide: Text.ElideRight
          }
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: {
              var bits = []
              if (catRoot.subtitle) bits.push(catRoot.subtitle)
              if (catRoot.changeItems.length > 0)
                bits.push(catRoot.changeItems.length + (catRoot.changeItems.length === 1 ? " change" : " changes"))
              else
                bits.push("In sync")
              bits.push(catRoot.expanded ? "press to hide" : "press to expand")
              return bits.join(" · ")
            }
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }
        }

        Column {
          id: catCountCol
          spacing: 0
          anchors.verticalCenter: parent.verticalCenter
          Text {
            textFormat: Text.PlainText
            text: catRoot.changeItems.length > 0 ? (String(catRoot.changeItems.length) + " 󰦓") : String(catRoot.totalCount)
            color: catRoot.changeItems.length > 0 ? root.accent : root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: true
            horizontalAlignment: Text.AlignRight
            anchors.right: parent.right
          }
          Text {
            textFormat: Text.PlainText
            text: catRoot.changeItems.length > 0 ? (catRoot.changeItems.length === 1 ? "change" : "changes") : (catRoot.totalCount === 1 ? "item" : "items")
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            horizontalAlignment: Text.AlignRight
            anchors.right: parent.right
          }
        }
      }

      MouseArea {
        id: catHeaderMa
        anchors.fill: parent
        cursorShape: Qt.PointingHandCursor
        hoverEnabled: true
        onClicked: catRoot.expanded = !catRoot.expanded
      }
    }

    Column {
      visible: catRoot.expanded
      width: parent.width
      spacing: Style.space(8)

      // Pending changes section if any
      Column {
        visible: catRoot.changeItems.length > 0
        width: parent.width
        spacing: Style.space(6)
        PanelSectionHeader { text: "PENDING CHANGES (" + catRoot.changeItems.length + ")"; foreground: root.foreground; fontFamily: root.fontFamily }
        Repeater {
          model: catRoot.changeItems
          Rectangle {
            id: catRowBox
            required property var modelData
            required property int index

            readonly property string rowKind: String(modelData.kind || "f")
            readonly property string rowId: String(modelData.itemId || "")
            readonly property string rowLabel: String(modelData.label || "")
            readonly property string rowSummary: String(modelData.summary || "")
            readonly property bool rowBoth: !!modelData.both
            readonly property bool included: !!(root.picks[root.pickId(rowKind, rowId)])
            readonly property string bothKey: rowKind === "f" ? rowId : (rowKind + ":" + rowId)
            readonly property string typeLabel: String(modelData.typeLabel || "")
            readonly property bool pickable: modelData.pickable !== false
            readonly property string rowAction: String(modelData.action || "")

            width: catRoot.width
            implicitHeight: catRowInnerStack.implicitHeight + Style.space(16)
            radius: Style.cornerRadius
            color: included ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.12) : root.cardBg
            border.width: 2
            border.color: included ? root.accent : root.foreground

            Column {
              id: catRowInnerStack
              anchors.left: parent.left
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              anchors.leftMargin: Style.space(10)
              anchors.rightMargin: Style.space(10)
              spacing: Style.space(6)

              Row {
                id: catRowInner
                width: parent.width
                spacing: Style.space(10)

                Rectangle {
                  width: 28
                  height: 28
                  radius: 4
                  anchors.verticalCenter: parent.verticalCenter
                  visible: catRowBox.pickable
                  color: catRowBox.included ? root.accent : Color.background
                  border.width: 2
                  border.color: root.foreground

                  Text {
                    textFormat: Text.PlainText
                    anchors.centerIn: parent
                    text: catRowBox.included ? "✓" : ""
                    color: Color.background
                    font.family: root.fontFamily
                    font.pixelSize: 18
                    font.bold: true
                  }

                  MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: root.togglePick(catRowBox.rowKind, catRowBox.rowId)
                  }
                }

                Column {
                  width: parent.width - (catRowBox.pickable ? 28 + catIncludeBtn.width : 0) - (catActionBtn.visible ? catActionBtn.width : 0) - catHideBtn.width - (catRowChoices.visible ? catRowChoices.width : 0) - parent.spacing * (1 + (catRowBox.pickable ? 2 : 0) + (catActionBtn.visible ? 1 : 0) + (catRowChoices.visible ? 1 : 0))
                  spacing: 2
                  anchors.verticalCenter: parent.verticalCenter

                  Text {
                    width: parent.width
                    textFormat: Text.PlainText
                    text: (catRowBox.typeLabel ? catRowBox.typeLabel + "  ·  " : "") + catRowBox.rowLabel
                    color: root.foreground
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.body
                    font.bold: true
                    wrapMode: Text.WordWrap
                  }
                  Text {
                    width: parent.width
                    textFormat: Text.PlainText
                    text: {
                      var st = Model.fileStatusLabel(catRowBox.modelData.status, catRowBox.modelData.removal)
                      var sum = catRowBox.rowSummary
                      var verb = catRowBox.modelData.removal ? " · will delete" : " · will sync"
                      if (!catRowBox.pickable) return Model.statusPrefix(st, sum) + sum
                      return Model.statusPrefix(st, sum) + sum + (catRowBox.included ? verb : " · skipped")
                    }
                    color: root.dim
                    font.family: root.fontFamily
                    font.pixelSize: Style.font.caption
                    wrapMode: Text.WordWrap
                  }

                  Flow {
                    visible: catRowBox.modelData && catRowBox.modelData.changes && catRowBox.modelData.changes.length > 0
                    width: parent.width
                    spacing: Style.space(4)
                    Repeater {
                      model: (catRowBox.modelData && catRowBox.modelData.changes) ? catRowBox.modelData.changes : []
                      Rectangle {
                        radius: Style.cornerRadius > 0 ? Style.space(4) : 2
                        color: Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.15)
                        border.width: 1
                        border.color: root.accent
                        implicitWidth: Math.min(parent.width, catChangeText.implicitWidth + Style.space(10))
                        implicitHeight: catChangeText.implicitHeight + Style.space(4)
                        Text {
                          id: catChangeText
                          anchors.centerIn: parent
                          width: Math.max(0, parent.width - Style.space(10))
                          wrapMode: Text.Wrap
                          textFormat: Text.PlainText
                          text: String(modelData)
                          color: root.foreground
                          font.family: root.fontFamily
                          font.pixelSize: Style.font.caption
                          font.bold: true
                        }
                      }
                    }
                  }
                }

                Row {
                  id: catRowChoices
                  visible: catRowBox.rowBoth && catRowBox.pickable
                  spacing: Style.space(4)
                  anchors.verticalCenter: parent.verticalCenter
                  Button {
                    text: "Keep local"
                    fontSize: Style.font.caption
                    foreground: root.foreground
                    fontFamily: root.fontFamily
                    selected: root.bothPicks[catRowBox.bothKey] === "local"
                    bordered: true
                    onClicked: root.selectSide(catRowBox.rowKind, catRowBox.rowId, "local")
                  }
                  Button {
                    text: "Take repo"
                    fontSize: Style.font.caption
                    foreground: root.foreground
                    fontFamily: root.fontFamily
                    selected: root.bothPicks[catRowBox.bothKey] === "repo"
                    bordered: true
                    onClicked: root.selectSide(catRowBox.rowKind, catRowBox.rowId, "repo")
                  }
                  Button {
                    visible: !!catRowBox.modelData.mergeable
                    text: "Merge"
                    fontSize: Style.font.caption
                    foreground: root.foreground
                    fontFamily: root.fontFamily
                    selected: root.bothPicks[catRowBox.bothKey] === "merge"
                    bordered: true
                    onClicked: root.selectSide(catRowBox.rowKind, catRowBox.rowId, "merge")
                  }
                }

                Button {
                  id: catActionBtn
                  visible: catRowBox.rowAction !== ""
                  text: Model.pluginActionLabel(catRowBox.rowAction)
                  iconText: Model.pluginActionIcon(catRowBox.rowAction)
                  tooltipText: Model.pluginActionTip(catRowBox.rowAction)
                  bordered: true
                  foreground: root.foreground
                  fontFamily: root.fontFamily
                  fontSize: Style.font.caption
                  anchors.verticalCenter: parent.verticalCenter
                  enabled: !root.busy
                  onClicked: root.runPluginAction(catRowBox.rowAction, catRowBox.rowId)
                }

                Button {
                  id: catIncludeBtn
                  visible: catRowBox.pickable
                  text: catRowBox.included ? "Included" : "Skip"
                  selected: catRowBox.included
                  bordered: true
                  foreground: root.foreground
                  fontFamily: root.fontFamily
                  fontSize: Style.font.caption
                  anchors.verticalCenter: parent.verticalCenter
                  onClicked: root.togglePick(catRowBox.rowKind, catRowBox.rowId)
                }

                Button {
                  id: catHideBtn
                  text: "Hide"
                  iconText: "󰈉"
                  tooltipText: "Hide this change so it doesn't bother you"
                  bordered: true
                  foreground: root.foreground
                  fontFamily: root.fontFamily
                  fontSize: Style.font.caption
                  anchors.verticalCenter: parent.verticalCenter
                  enabled: !root.busy
                  onClicked: root.hideItem(catRowBox.rowKind, catRowBox.rowId)
                }
              }

              // The effect and the diff get the full row width, not the text column.
              RowDiff {
                width: parent.width
                item: catRowBox.modelData
              }
            }

            MouseArea {
              z: -1
              anchors.fill: parent
              enabled: catRowBox.pickable
              cursorShape: Qt.PointingHandCursor
              onClicked: root.togglePick(catRowBox.rowKind, catRowBox.rowId)
            }
          }
        }
      }

      // Tracked files & settings
      Loader {
        visible: catRoot.extraContent !== null
        width: parent.width
        sourceComponent: catRoot.extraContent
      }

      Column {
        visible: catRoot.extraContent === null && catRoot.files.length > 0
        width: parent.width
        spacing: Style.space(6)
        PanelSectionHeader { text: "TRACKED FILES (" + catRoot.files.length + ")"; foreground: root.foreground; fontFamily: root.fontFamily }
        Repeater {
          model: catRoot.files
          FileRow {
            required property var modelData
            width: parent.width
            pathLabel: modelData.path
            localPath: modelData.local_path || ""
            repoPath: modelData.repo_path || ""
            summary: modelData.summary
            statusLabel: Model.fileStatusLabel(modelData.status, modelData.removal) + (modelData.portable ? "" : " · Machine-specific")
          }
        }
      }
    }
  }

  component ChangeSection: Column {
    id: sectionRoot
    property string title: ""
    property string subtitle: ""
    property var files: []
    property bool both: false
    property bool mixed: false
    property string kind: "f"
    property string idField: "path"
    property string labelField: "path"
    property string summaryField: "summary"
    property bool expanded: false
    property bool bulkPickable: true
    readonly property int includedCount: {
      var _ = root.picks
      return Model.pickedInItems(sectionRoot.mixed ? files : [], root.picks)
    }
    width: parent ? parent.width : 100
    spacing: Style.space(8)
    visible: files && files.length > 0

    Rectangle {
      width: parent.width
      implicitHeight: headerInner.implicitHeight + Style.space(14)
      radius: Style.cornerRadius
      color: headerMa.containsMouse || sectionRoot.expanded
        ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.12)
        : root.cardBg
      border.width: sectionRoot.expanded ? 2 : 1
      border.color: sectionRoot.expanded ? root.accent : root.cardBorder

      Row {
        id: headerInner
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.verticalCenter: parent.verticalCenter
        anchors.leftMargin: Style.space(12)
        anchors.rightMargin: Style.space(12)
        spacing: Style.space(10)

        Text {
          textFormat: Text.PlainText
          text: sectionRoot.expanded ? "▼" : "▶"
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.body
          font.bold: true
          anchors.verticalCenter: parent.verticalCenter
          width: Style.space(16)
        }

        Column {
          width: parent.width - Style.space(16) - countCol.width - parent.spacing * 2
          spacing: 2
          anchors.verticalCenter: parent.verticalCenter
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: sectionRoot.title
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: true
            elide: Text.ElideRight
          }
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: {
              var bits = []
              if (sectionRoot.subtitle) bits.push(sectionRoot.subtitle)
              if (sectionRoot.mixed)
                bits.push(sectionRoot.includedCount + " included")
              bits.push(sectionRoot.expanded ? "press to hide" : "press to expand")
              return bits.join(" · ")
            }
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }
        }

        Column {
          id: countCol
          spacing: 0
          anchors.verticalCenter: parent.verticalCenter
          Text {
            textFormat: Text.PlainText
            text: String(sectionRoot.files ? sectionRoot.files.length : 0)
            color: root.accent
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: true
            horizontalAlignment: Text.AlignRight
            anchors.right: parent.right
          }
          Text {
            textFormat: Text.PlainText
            text: (sectionRoot.files && sectionRoot.files.length === 1) ? "item" : "items"
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            horizontalAlignment: Text.AlignRight
            anchors.right: parent.right
          }
        }
      }

      MouseArea {
        id: headerMa
        anchors.fill: parent
        cursorShape: Qt.PointingHandCursor
        hoverEnabled: true
        onClicked: sectionRoot.expanded = !sectionRoot.expanded
      }
    }

    Row {
      visible: sectionRoot.expanded && sectionRoot.mixed && sectionRoot.bulkPickable
      spacing: Style.space(6)
      Button {
        text: "Select all"
        iconText: "󰒆"
        tooltipText: "Tick every item in " + sectionRoot.title
        fontSize: Style.font.caption
        foreground: root.foreground
        fontFamily: root.fontFamily
        bordered: true
        enabled: sectionRoot.includedCount < sectionRoot.files.length
        onClicked: root.pickItems(sectionRoot.files, true)
      }
      Button {
        text: "Select none"
        iconText: "󰒇"
        tooltipText: "Untick every item in " + sectionRoot.title
        fontSize: Style.font.caption
        foreground: root.foreground
        fontFamily: root.fontFamily
        bordered: true
        enabled: sectionRoot.includedCount > 0
        onClicked: root.pickItems(sectionRoot.files, false)
      }
    }

    Repeater {
      model: sectionRoot.expanded ? files : []

      Rectangle {
        id: rowBox
        required property var modelData
        required property int index

        readonly property string rowKind: sectionRoot.mixed ? String(modelData.kind || sectionRoot.kind) : sectionRoot.kind
        readonly property string rowId: sectionRoot.mixed ? String(modelData.itemId || "") : String(modelData[sectionRoot.idField] || "")
        readonly property string rowLabel: sectionRoot.mixed ? String(modelData.label || "") : String(modelData[sectionRoot.labelField] || "")
        readonly property string rowSummary: {
          if (sectionRoot.mixed) return String(modelData.summary || "")
          var sum = String(modelData[sectionRoot.summaryField] || "")
          if (sectionRoot.kind === "p")
            sum = sum + " · " + String(modelData.changed_count || 0) + " files"
          return sum
        }
        readonly property bool rowBoth: sectionRoot.mixed ? !!modelData.both : sectionRoot.both
        readonly property bool included: !!(root.picks[root.pickId(rowKind, rowId)])
        readonly property string bothKey: rowKind === "f" ? rowId : (rowKind + ":" + rowId)
        readonly property string typeLabel: sectionRoot.mixed ? String(modelData.typeLabel || "") : ""
        readonly property bool pickable: modelData.pickable !== false
        readonly property string rowAction: String(modelData.action || "")

        width: sectionRoot.width
        implicitHeight: rowInnerStack.implicitHeight + Style.space(16)
        radius: Style.cornerRadius
        color: included ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.12) : root.cardBg
        border.width: 2
        border.color: included ? root.accent : root.foreground

        Column {
          id: rowInnerStack
          anchors.left: parent.left
          anchors.right: parent.right
          anchors.verticalCenter: parent.verticalCenter
          anchors.leftMargin: Style.space(10)
          anchors.rightMargin: Style.space(10)
          spacing: Style.space(6)

          Row {
            id: rowInner
            width: parent.width
            spacing: Style.space(10)

            Rectangle {
              width: 28
              height: 28
              radius: 4
              anchors.verticalCenter: parent.verticalCenter
              visible: rowBox.pickable
              color: rowBox.included ? root.accent : Color.background
              border.width: 2
              border.color: root.foreground

              Text {
                textFormat: Text.PlainText
                anchors.centerIn: parent
                text: rowBox.included ? "✓" : ""
                color: Color.background
                font.family: root.fontFamily
                font.pixelSize: 18
                font.bold: true
              }

              MouseArea {
                anchors.fill: parent
                cursorShape: Qt.PointingHandCursor
                onClicked: root.togglePick(rowBox.rowKind, rowBox.rowId)
              }
            }

            Column {
              width: parent.width - (rowBox.pickable ? 28 + includeBtn.width : 0) - (actionBtn.visible ? actionBtn.width : 0) - hideBtn.width - (rowChoices.visible ? rowChoices.width : 0) - parent.spacing * (1 + (rowBox.pickable ? 2 : 0) + (actionBtn.visible ? 1 : 0) + (rowChoices.visible ? 1 : 0))
              spacing: 2
              anchors.verticalCenter: parent.verticalCenter

              Text {
                width: parent.width
                textFormat: Text.PlainText
                text: (rowBox.typeLabel ? rowBox.typeLabel + "  ·  " : "") + rowBox.rowLabel
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
                font.bold: true
                wrapMode: Text.WordWrap
              }
              Text {
                width: parent.width
                textFormat: Text.PlainText
                text: {
                  var st = Model.fileStatusLabel(rowBox.modelData.status, rowBox.modelData.removal)
                  var sum = rowBox.rowSummary
                  var verb = rowBox.modelData.removal ? " · will delete" : " · will sync"
                  if (!rowBox.pickable) return Model.statusPrefix(st, sum) + sum
                  return Model.statusPrefix(st, sum) + sum + (rowBox.included ? verb : " · skipped")
                }
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                wrapMode: Text.WordWrap
              }

              Flow {
                visible: rowBox.modelData && rowBox.modelData.changes && rowBox.modelData.changes.length > 0
                width: parent.width
                spacing: Style.space(4)
                Repeater {
                  model: (rowBox.modelData && rowBox.modelData.changes) ? rowBox.modelData.changes : []
                  Rectangle {
                    radius: Style.cornerRadius > 0 ? Style.space(4) : 2
                    color: Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.15)
                    border.width: 1
                    border.color: root.accent
                    implicitWidth: Math.min(parent.width, changeText.implicitWidth + Style.space(10))
                    implicitHeight: changeText.implicitHeight + Style.space(4)
                    Text {
                      id: changeText
                      anchors.centerIn: parent
                      width: Math.max(0, parent.width - Style.space(10))
                      wrapMode: Text.Wrap
                      textFormat: Text.PlainText
                      text: String(modelData)
                      color: root.foreground
                      font.family: root.fontFamily
                      font.pixelSize: Style.font.caption
                      font.bold: true
                    }
                  }
                }
              }
            }

            Row {
              id: rowChoices
              visible: rowBox.rowBoth && rowBox.pickable
              spacing: Style.space(4)
              anchors.verticalCenter: parent.verticalCenter
              Button {
                text: "Keep local"
                fontSize: Style.font.caption
                foreground: root.foreground
                fontFamily: root.fontFamily
                selected: root.bothPicks[rowBox.bothKey] === "local"
                bordered: true
                onClicked: root.selectSide(rowBox.rowKind, rowBox.rowId, "local")
              }
              Button {
                text: "Take repo"
                fontSize: Style.font.caption
                foreground: root.foreground
                fontFamily: root.fontFamily
                selected: root.bothPicks[rowBox.bothKey] === "repo"
                bordered: true
                onClicked: root.selectSide(rowBox.rowKind, rowBox.rowId, "repo")
              }
              Button {
                visible: !!rowBox.modelData.mergeable
                text: "Merge"
                fontSize: Style.font.caption
                foreground: root.foreground
                fontFamily: root.fontFamily
                selected: root.bothPicks[rowBox.bothKey] === "merge"
                bordered: true
                onClicked: root.selectSide(rowBox.rowKind, rowBox.rowId, "merge")
              }
            }

            Button {
              id: actionBtn
              visible: rowBox.rowAction !== ""
              text: Model.pluginActionLabel(rowBox.rowAction)
              iconText: Model.pluginActionIcon(rowBox.rowAction)
              tooltipText: Model.pluginActionTip(rowBox.rowAction)
              bordered: true
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              anchors.verticalCenter: parent.verticalCenter
              enabled: !root.busy
              onClicked: root.runPluginAction(rowBox.rowAction, rowBox.rowId)
            }

            Button {
              id: includeBtn
              visible: rowBox.pickable
              text: rowBox.included ? "Included" : "Skip"
              selected: rowBox.included
              bordered: true
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              anchors.verticalCenter: parent.verticalCenter
              onClicked: root.togglePick(rowBox.rowKind, rowBox.rowId)
            }

            Button {
              id: hideBtn
              text: "Hide"
              iconText: "󰈉"
              tooltipText: "Hide this change so it doesn't bother you"
              bordered: true
              foreground: root.foreground
              fontFamily: root.fontFamily
              fontSize: Style.font.caption
              anchors.verticalCenter: parent.verticalCenter
              enabled: !root.busy
              onClicked: root.hideItem(rowBox.rowKind, rowBox.rowId)
            }
          }

          // The effect and the diff get the full row width, not the text column.
          RowDiff {
            width: parent.width
            item: rowBox.modelData
          }
        }

        MouseArea {
          z: -1
          anchors.fill: parent
          enabled: rowBox.pickable
          cursorShape: Qt.PointingHandCursor
          onClicked: root.togglePick(rowBox.rowKind, rowBox.rowId)
        }
      }
    }
  }

  // The row's effect line and its evidence: the file diff, the commit diff of
  // a git plugin, or (for a bundle) the diffs of the files that changed,
  // loaded only when opened so the snapshot stays small.
  component RowDiff: Column {
    id: diffRoot
    property var item: null
    property bool open: false
    readonly property string effect: item ? String(item.effect || "") : ""
    readonly property bool lazy: !!(item && item.lazyDiff)
    // A file or plugin list row past the snapshot's diff budget loads it when opened.
    readonly property bool deferred: !!(item && item.diffDeferred)
    readonly property string lazyKey: Model.lazyDiffKey(item)
    readonly property var lazyEntry: lazyKey ? root.bundleDiffCache[lazyKey] : null
    readonly property var bundleEntry: lazy ? lazyEntry : null
    readonly property string preview: deferred ? String((lazyEntry && lazyEntry.preview) || "") : (item ? String(item.preview || "") : "")
    readonly property bool hasDiff: preview !== "" || lazyKey !== ""
    // On a both-sides row, the picked choice's result replaces the plain diff.
    readonly property var choices: (deferred && lazyEntry && lazyEntry.choices) ? lazyEntry.choices : (item ? item.choices : null)
    readonly property string choiceKey: {
      if (!item) return ""
      var k = String(item.kind || "f") === "f" ? String(item.itemId || "") : (item.kind + ":" + item.itemId)
      return String(root.bothPicks[k] || "")
    }
    readonly property bool showingChoice: !!(choices && choiceKey && choices[choiceKey])
    spacing: Style.space(4)
    visible: effect !== "" || hasDiff

    // "Take repo: …" and "Keep local: …" each get a line of their own.
    Repeater {
      model: diffRoot.effect ? diffRoot.effect.split(" · ") : []
      Text {
        required property string modelData
        width: diffRoot.width
        textFormat: Text.PlainText
        text: modelData
        color: root.foreground
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        font.bold: modelData.indexOf(":") > 0 && modelData.indexOf(":") < 12
        wrapMode: Text.WordWrap
      }
    }

    Text {
      visible: diffRoot.hasDiff
      textFormat: Text.PlainText
      text: (diffRoot.open ? "▼ Hide " : "▶ Show ")
        + (diffRoot.showingChoice ? "what " + diffRoot.choices[diffRoot.choiceKey].label + " changes" : "diff")
      color: root.accent
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
      font.bold: true
      MouseArea {
        anchors.fill: parent
        cursorShape: Qt.PointingHandCursor
        onClicked: {
          diffRoot.open = !diffRoot.open
          if (diffRoot.open && diffRoot.lazyKey) root.loadBundleDiff(diffRoot.lazyKey)
        }
      }
    }

    readonly property string diffBody: {
      if (diffRoot.deferred && !diffRoot.lazyEntry) return "Loading…"
      if (diffRoot.deferred && diffRoot.lazyEntry.error) return diffRoot.lazyEntry.error
      if (diffRoot.showingChoice) return Model.choiceDiffText(diffRoot.choices, diffRoot.choiceKey)
      if (!diffRoot.lazy) return diffRoot.preview
      var e = diffRoot.bundleEntry
      if (!e) return "Loading…"
      if (e.error) return e.error
      var parts = []
      for (var i = 0; i < e.files.length; i++) {
        var f = e.files[i]
        parts.push("── " + f.path + (f.effect ? "  ·  " + f.effect : ""))
        parts.push(f.preview || "(no text diff)")
      }
      if (e.more > 0) parts.push("… " + e.more + " more changed files")
      return parts.join("\n")
    }

    Text {
      visible: diffRoot.open
      width: parent.width
      textFormat: Text.PlainText
      text: (diffRoot.choices && !diffRoot.showingChoice
          ? "Pick Keep local, Take repo or Merge to see what that choice changes on each side. "
          : "")
        + Model.diffLegend(diffRoot.diffBody)
      color: root.dim
      font.family: root.fontFamily
      font.pixelSize: Style.font.caption
      wrapMode: Text.WordWrap
    }
    readonly property color addColor: root.diffAdd
    readonly property color removeColor: root.diffRemove

    Rectangle {
      visible: diffRoot.open
      width: parent.width
      implicitHeight: diffLines.implicitHeight + Style.space(12)
      radius: Style.cornerRadius > 0 ? Style.space(4) : 0
      color: Color.background
      border.width: 1
      border.color: root.cardBorder

      Column {
        id: diffLines
        x: Style.space(6)
        y: Style.space(6)
        width: parent.width - Style.space(12)
        Repeater {
          model: diffRoot.open ? Model.diffLines(diffRoot.diffBody) : []
          Rectangle {
            required property var modelData
            readonly property string kind: modelData.kind
            width: diffLines.width
            implicitHeight: lineText.implicitHeight
            color: kind === "add" ? Qt.rgba(diffRoot.addColor.r, diffRoot.addColor.g, diffRoot.addColor.b, 0.12)
              : kind === "remove" ? Qt.rgba(diffRoot.removeColor.r, diffRoot.removeColor.g, diffRoot.removeColor.b, 0.12)
              : "transparent"
            Text {
              id: lineText
              x: Style.space(2)
              width: parent.width - Style.space(4)
              textFormat: Text.PlainText
              wrapMode: Text.WrapAnywhere
              font.family: "monospace"
              font.pixelSize: Style.font.caption
              font.bold: parent.kind === "head"
              // A moved line shows ↕ in place of its +/- sign.
              text: parent.kind === "moved" ? "↕" + parent.modelData.text.substring(1) : (parent.modelData.text === "" ? " " : parent.modelData.text)
              color: parent.kind === "moved" ? Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.45)
                : parent.kind === "add" ? diffRoot.addColor
                : parent.kind === "remove" ? diffRoot.removeColor
                : parent.kind === "hunk" ? root.accent
                : parent.kind === "head" ? root.dim
                : root.foreground
            }
          }
        }
      }
    }
  }

  component PickRow: Rectangle {
    id: pickRoot
    property string kind: "f"
    property string itemId: ""
    property string pathLabel: ""
    property string summary: ""
    property string statusLabel: ""
    property bool both: false
    readonly property bool checked: root.isPicked(kind, itemId)
    readonly property string bothKey: kind === "f" ? itemId : (kind + ":" + itemId)
    readonly property string direction: {
      var s = String(statusLabel || "").toLowerCase()
      if (s.indexOf("incoming") !== -1 || s === "new in repo") return "in"
      if (s.indexOf("local") !== -1 || s.indexOf("this machine") !== -1) return "out"
      if (s.indexOf("both") !== -1) return "both"
      return ""
    }

    width: parent ? parent.width : 100
    implicitHeight: innerCol.implicitHeight + Style.space(14)
    radius: Style.cornerRadius
    color: checked ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.10) : root.cardBg
    border.width: 1
    border.color: checked ? root.accent : root.cardBorder

    Column {
      id: innerCol
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.top: parent.top
      anchors.leftMargin: Style.space(10)
      anchors.rightMargin: Style.space(10)
      anchors.topMargin: Style.space(8)
      spacing: Style.space(8)

      Row {
        width: parent.width
        spacing: Style.space(10)

        // Visible checkbox: 22px square, strong border, label beside it.
        Item {
          width: Style.space(22)
          height: Style.space(22)
          anchors.verticalCenter: parent.verticalCenter

          Rectangle {
            anchors.fill: parent
            radius: 4
            color: pickRoot.checked ? root.accent : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.06)
            border.width: 2
            border.color: pickRoot.checked ? root.accent : root.foreground
          }
          Text {
            textFormat: Text.PlainText
            anchors.centerIn: parent
            text: pickRoot.checked ? "✓" : ""
            color: Color.background
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
            font.bold: true
          }
          MouseArea {
            anchors.fill: parent
            cursorShape: Qt.PointingHandCursor
            onClicked: root.togglePick(pickRoot.kind, pickRoot.itemId)
          }
        }

        Column {
          width: parent.width - Style.space(22) - Style.space(10) - includeSwitch.width - Style.space(10)
          spacing: 2
          anchors.verticalCenter: parent.verticalCenter

          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: pickRoot.pathLabel
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
            font.bold: true
            wrapMode: Text.WordWrap
          }
          Text {
            width: parent.width
            textFormat: Text.PlainText
            text: {
              var bits = []
              if (pickRoot.statusLabel) bits.push(pickRoot.statusLabel)
              if (pickRoot.summary) bits.push(pickRoot.summary)
              bits.push(pickRoot.checked ? "will sync" : "skipped")
              return bits.join(" · ")
            }
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            wrapMode: Text.WordWrap
          }
        }

        Column {
          id: includeSwitch
          spacing: 2
          anchors.verticalCenter: parent.verticalCenter
          Text {
            textFormat: Text.PlainText
            text: pickRoot.checked ? "Include" : "Skip"
            color: pickRoot.checked ? root.accent : root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            font.bold: true
            anchors.horizontalCenter: parent.horizontalCenter
          }
          ToggleSwitch {
            checked: pickRoot.checked
            foreground: root.foreground
            accent: root.accent
            onToggled: root.togglePick(pickRoot.kind, pickRoot.itemId)
          }
        }
      }

      Row {
        visible: pickRoot.both
        spacing: Style.space(6)
        Button {
          text: "Keep local"
          fontSize: Style.font.caption
          foreground: root.foreground
          fontFamily: root.fontFamily
          selected: root.bothPicks[pickRoot.bothKey] === "local"
          bordered: true
          onClicked: root.selectSide(pickRoot.kind, pickRoot.itemId, "local")
        }
        Button {
          text: "Take repo"
          fontSize: Style.font.caption
          foreground: root.foreground
          fontFamily: root.fontFamily
          selected: root.bothPicks[pickRoot.bothKey] === "repo"
          bordered: true
          onClicked: root.selectSide(pickRoot.kind, pickRoot.itemId, "repo")
        }
      }
    }

    MouseArea {
      z: -1
      anchors.fill: parent
      cursorShape: Qt.PointingHandCursor
      onClicked: root.togglePick(pickRoot.kind, pickRoot.itemId)
    }
  }

  component FileRow: Rectangle {
    id: fileRowRoot
    property string pathLabel: ""
    property string localPath: ""
    property string repoPath: ""
    property string summary: ""
    property string statusLabel: ""
    property Component extra: Item { width: 0; height: 1 }
    property bool clickable: true
    width: parent ? parent.width : 100
    implicitHeight: Math.max(fileCol.implicitHeight, extraLoader.implicitHeight) + Style.space(12)
    radius: Style.cornerRadius
    color: root.cardBg
    border.width: 1
    border.color: root.cardBorder

    Row {
      anchors.fill: parent
      anchors.leftMargin: Style.space(8)
      anchors.rightMargin: Style.space(8)
      spacing: Style.space(6)

      Column {
        id: fileCol
        width: parent.width - (extraLoader.item ? extraLoader.width + parent.spacing : 0) - (fileRowRoot.clickable ? actionButtons.width + parent.spacing : 0)
        anchors.verticalCenter: parent.verticalCenter
        spacing: 2
        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: fileRowRoot.pathLabel
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.font.bodySmall
          font.bold: true
          elide: Text.ElideMiddle
        }
        Text {
          width: parent.width
          textFormat: Text.PlainText
          text: fileRowRoot.summary + (fileRowRoot.statusLabel ? " · " + fileRowRoot.statusLabel : "")
          color: root.dim
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          elide: Text.ElideRight
        }
      }

      Loader {
        id: extraLoader
        anchors.verticalCenter: parent.verticalCenter
        sourceComponent: fileRowRoot.extra
      }

      Row {
        id: actionButtons
        visible: fileRowRoot.clickable
        spacing: Style.space(4)
        anchors.verticalCenter: parent.verticalCenter

        Rectangle {
          id: fmBtn
          width: Style.space(30)
          height: Style.space(28)
          radius: Style.cornerRadius > 0 ? Style.space(4) : 0
          color: fmMa.containsMouse ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.22) : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.06)
          border.width: 1
          border.color: fmMa.containsMouse ? root.accent : root.cardBorder

          Text {
            anchors.centerIn: parent
            textFormat: Text.PlainText
            text: "󰉋"
            color: fmMa.containsMouse ? root.accent : root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
          }

          MouseArea {
            id: fmMa
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.openFile(fileRowRoot.pathLabel, fileRowRoot.localPath, fileRowRoot.repoPath)
          }

          PanelToolTip {
            visible: fmMa.containsMouse
            text: "Open file location"
          }
        }

        Rectangle {
          id: termBtn
          width: Style.space(30)
          height: Style.space(28)
          radius: Style.cornerRadius > 0 ? Style.space(4) : 0
          color: termMa.containsMouse ? Qt.rgba(root.accent.r, root.accent.g, root.accent.b, 0.22) : Qt.rgba(root.foreground.r, root.foreground.g, root.foreground.b, 0.06)
          border.width: 1
          border.color: termMa.containsMouse ? root.accent : root.cardBorder

          Text {
            anchors.centerIn: parent
            textFormat: Text.PlainText
            text: "󰞷"
            color: termMa.containsMouse ? root.accent : root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.bodySmall
          }

          MouseArea {
            id: termMa
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.openTerminal(fileRowRoot.pathLabel, fileRowRoot.localPath, fileRowRoot.repoPath)
          }

          PanelToolTip {
            visible: termMa.containsMouse
            text: "Open in terminal"
          }
        }
      }
    }
  }

  component QuickPill: Rectangle {
    property string icon: ""
    property string label: ""
    property string value: ""
    property color highlightColor: root.foreground
    implicitHeight: Style.space(42)
    radius: Style.cornerRadius
    color: root.cardBg
    border.width: 1
    border.color: root.cardBorder
    Column {
      anchors.centerIn: parent
      spacing: 1
      Row {
        anchors.horizontalCenter: parent.horizontalCenter
        spacing: Style.space(4)
        Text {
          textFormat: Text.PlainText
          text: icon
          color: highlightColor
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
        }
        Text {
          textFormat: Text.PlainText
          text: value
          color: highlightColor
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          font.bold: true
        }
      }
      Text {
        textFormat: Text.PlainText
        anchors.horizontalCenter: parent.horizontalCenter
        text: label
        color: root.dim
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption - 2
      }
    }
  }

  component CardBox: Rectangle {
    default property alias content: innerCol.children
    width: parent.width
    implicitHeight: innerCol.implicitHeight + Style.space(16)
    radius: Style.cornerRadius
    color: root.cardBg
    border.width: 1
    border.color: root.cardBorder

    Column {
      id: innerCol
      anchors.left: parent.left
      anchors.right: parent.right
      anchors.top: parent.top
      anchors.margins: Style.space(8)
      spacing: Style.space(6)
    }
  }

  component TablePair: Item {
    property string label: ""
    property string value: ""
    width: parent.width
    implicitHeight: Math.max(pairLabel.implicitHeight, pairVal.implicitHeight)
    Text {
      id: pairLabel
      textFormat: Text.PlainText
      text: label
      color: root.dim
      font.family: root.fontFamily
      font.pixelSize: Style.font.bodySmall
      anchors.left: parent.left
      anchors.top: parent.top
      width: Math.min(Style.space(140), parent.width * 0.34)
      wrapMode: Text.WordWrap
    }
    Text {
      id: pairVal
      textFormat: Text.PlainText
      text: value
      color: root.foreground
      font.family: root.fontFamily
      font.pixelSize: Style.font.bodySmall
      anchors.left: pairLabel.right
      anchors.leftMargin: Style.space(8)
      anchors.right: parent.right
      wrapMode: Text.WordWrap
    }
  }
}
