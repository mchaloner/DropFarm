// Dropfarm panel for After Effects: submit comps to the farm from a dockable panel.
//
// Install once per machine with install_ae.bat / install_ae.command (in the Dropfarm folder), restart
// After Effects, then open Window > Dropfarm Submit and dock it wherever you like. The installed stub loads
// this file from Dropbox, so updates reach every machine.
//
// You can also run this file directly (File > Scripts > Run Script File...) for a floating panel.
// Needs Settings > Scripting & Expressions > "Allow Scripts to Write Files and Access Network".
//
// Pressing Submit saves the project and hands everything to submit.py, which snapshots the project
// in Dropbox and sends the job to the manager - the same path as the Houdini submitter.

(function dropfarmPanel(thisObj) {
    var isWin = $.os.indexOf("Windows") !== -1;
    var SEP = isWin ? "\\" : "/";
    var root = $.global.__dropfarmRoot ? Folder($.global.__dropfarmRoot) : File($.fileName).parent.parent;
    var host = $.global.__dropfarmPanelHost || (thisObj instanceof Panel ? thisObj : null);
    $.global.__dropfarmPanelHost = null;
    var cache = $.global.__dropfarmTemplates || ($.global.__dropfarmTemplates = {rs: [], om: []});

    // ------------------------------------------------------------ project helpers
    var comps = [];

    function listComps() {
        var out = [];
        if (!app.project) return out;
        for (var i = 1; i <= app.project.numItems; i++) {
            if (app.project.item(i) instanceof CompItem) out.push(app.project.item(i));
        }
        out.sort(function (a, b) { return a.name.toLowerCase() < b.name.toLowerCase() ? -1 : 1; });
        return out;
    }
    function offsetOf(comp) { return Math.round(comp.displayStartTime / comp.frameDuration); }
    function workArea(comp) {
        var s = Math.round(comp.workAreaStart / comp.frameDuration);
        var n = Math.max(1, Math.round(comp.workAreaDuration / comp.frameDuration));
        return [s + offsetOf(comp), s + n - 1 + offsetOf(comp)];
    }
    function queuedOutput(comp) {
        var rq = app.project.renderQueue;
        for (var r = 1; r <= rq.numItems; r++) {
            var item = rq.item(r);
            if (item.comp && item.comp.id === comp.id && item.numOutputModules > 0) {
                var f = item.outputModule(1).file;
                if (f) return f.fsName;
            }
        }
        return "";
    }
    function defaultOutput(comp) {
        var q = queuedOutput(comp);
        if (q) return q;
        var safe = comp.name.replace(/[\\\/:*?"<>|]/g, "_");
        return app.project.file.parent.fsName + SEP + "render" + SEP + safe + SEP + safe + "_[#####].png";
    }
    function loadTemplates(comp) {
        // Template names come from After Effects itself: add a temporary render queue item, read, remove.
        try {
            var tmp = app.project.renderQueue.items.add(comp);
            var rs = tmp.templates, om = tmp.outputModule(1).templates;
            tmp.remove();
            cache.rs = []; cache.om = [];
            for (var i = 0; i < rs.length; i++) if (rs[i].indexOf("_HIDDEN") !== 0) cache.rs.push(rs[i]);
            for (var j = 0; j < om.length; j++) if (om[j].indexOf("_HIDDEN") !== 0) cache.om.push(om[j]);
        } catch (e) { /* not fatal */ }
    }
    function managerUrl() {
        var files = [File(root.fsName + "/dropfarm.json"), File(Folder("~").fsName + "/.dropfarm/config.json")];
        var url = "";
        for (var i = 0; i < files.length; i++) {
            var f = files[i];
            if (f.exists && f.open("r")) {
                var m = f.read().match(/"manager_url"\s*:\s*"([^"]+)"/);
                f.close();
                if (m) url = m[1];
            }
        }
        return url;
    }

    // ------------------------------------------------------------ UI
    var w = host || new Window("palette", "Dropfarm Submit", undefined, {resizeable: true});
    w.orientation = "column";
    w.alignChildren = ["fill", "top"];
    w.spacing = 6;
    w.margins = 8;

    function row(parent, label, width) {
        var g = parent.add("group");
        g.orientation = "row"; g.alignChildren = ["left", "center"]; g.alignment = ["fill", "top"]; g.spacing = 4;
        if (label) { var l = g.add("statictext", undefined, label); l.preferredSize.width = width || 62; }
        return g;
    }

    var gComp = row(w, "Comp");
    var dComp = gComp.add("dropdownlist", undefined, ["Active comp"]);
    dComp.alignment = ["fill", "center"]; dComp.preferredSize.width = 140;
    var bRefresh = gComp.add("button", undefined, "Refresh");
    bRefresh.preferredSize.width = 62;
    bRefresh.helpTip = "Reload the comps and templates (after opening another project)";

    var gRange = row(w, "Frames");
    var eStart = gRange.add("edittext", undefined, ""); eStart.characters = 6;
    gRange.add("statictext", undefined, "to");
    var eEnd = gRange.add("edittext", undefined, ""); eEnd.characters = 6;
    gRange.add("statictext", undefined, "step");
    var eStep = gRange.add("edittext", undefined, "1"); eStep.characters = 3;
    eStart.helpTip = eEnd.helpTip = "Frame numbers as shown in the comp. Blank = the comp's work area.";

    var gOut = row(w, "Output");
    var eOut = gOut.add("edittext", undefined, "");
    eOut.alignment = ["fill", "center"]; eOut.preferredSize.width = 140;
    eOut.helpTip = "Blank = the comp's render queue output, or render/<comp>/<comp>_[#####].png beside the project.\n" +
        "Image sequences split across machines; a .mov/.mp4 renders on one machine.";
    var bOut = gOut.add("button", undefined, "...");
    bOut.preferredSize.width = 30;

    var gRS = row(w, "Settings");
    var dRS = gRS.add("dropdownlist", undefined, ["(default)"]); dRS.alignment = ["fill", "center"];
    var gOM = row(w, "Module");
    var dOM = gOM.add("dropdownlist", undefined, ["(default)"]); dOM.alignment = ["fill", "center"];
    dOM.helpTip = "Output module template. Use an image sequence (PNG, TIFF, EXR...) to split the render across machines.";

    var gNums = row(w, "Per task");
    var eChunk = gNums.add("edittext", undefined, "0"); eChunk.characters = 4;
    eChunk.helpTip = "Frames per task. 0 = auto-sized from measured load and render times.";
    gNums.add("statictext", undefined, "Priority");
    var ePri = gNums.add("edittext", undefined, "50"); ePri.characters = 4;
    gNums.add("statictext", undefined, "Pool");
    var ePool = gNums.add("edittext", undefined, ""); ePool.characters = 6;

    var gEx = row(w, "Existing");
    var dEx = gEx.add("dropdownlist", undefined, ["Overwrite", "Skip existing"]); dEx.selection = 0;
    dEx.helpTip = "Skip existing: frames already on disk aren't rendered again.";

    var bSubmit = w.add("button", undefined, "Submit to Dropfarm");
    bSubmit.preferredSize.height = 34;
    var gLinks = w.add("group"); gLinks.alignment = ["fill", "top"]; gLinks.spacing = 4;
    var bFill = gLinks.add("button", undefined, "Fill from comp");
    bFill.helpTip = "Put the comp's work area and output into the fields, to edit them";
    var bMonitor = gLinks.add("button", undefined, "Open monitor");
    var status = w.add("statictext", undefined, "", {multiline: true});
    status.alignment = ["fill", "top"];
    status.preferredSize.height = 44;

    function say(msg) { status.text = msg; }

    function fillDropdown(dd, items, keep) {
        dd.removeAll();
        dd.add("item", "(default)");
        var sel = 0;
        for (var i = 0; i < items.length; i++) {
            dd.add("item", items[i]);
            if (items[i] === keep) sel = i + 1;
        }
        dd.selection = sel;
    }

    function refresh(withTemplates) {
        var keep = dComp.selection ? dComp.selection.text : "Active comp";
        comps = listComps();
        dComp.removeAll();
        dComp.add("item", "Active comp");
        var sel = 0;
        for (var i = 0; i < comps.length; i++) {
            dComp.add("item", comps[i].name);
            if (comps[i].name === keep) sel = i + 1;
        }
        dComp.selection = sel;
        if ((withTemplates || !cache.om.length) && comps.length) loadTemplates(comps[0]);
        var keepRS = dRS.selection && dRS.selection.index ? dRS.selection.text : "";
        var keepOM = dOM.selection && dOM.selection.index ? dOM.selection.text : "";
        fillDropdown(dRS, cache.rs, keepRS);
        fillDropdown(dOM, cache.om, keepOM);
        if (!keepOM) {   // default to a sequence output module: those can be split across machines
            for (var o = 0; o < cache.om.length; o++) {
                if (/sequence/i.test(cache.om[o])) { dOM.selection = o + 1; break; }
            }
        }
        if (!app.project || !app.project.file) say("Save the project inside Dropbox to submit.");
        else if (!comps.length) say("This project has no comps.");
        else say(comps.length + " comp" + (comps.length === 1 ? "" : "s") + ". Pick one, or submit the active comp.");
        try { w.layout.layout(true); } catch (e) { /* first layout */ }
    }

    function chosenComp() {
        if (!dComp.selection || dComp.selection.index === 0) {
            var a = app.project ? app.project.activeItem : null;
            return a instanceof CompItem ? a : null;
        }
        var c = comps[dComp.selection.index - 1];
        try { if (c && c.name) return c; } catch (e) { /* comp was deleted */ }
        return null;
    }

    dComp.onChange = function () { eStart.text = ""; eEnd.text = ""; eOut.text = ""; };
    bRefresh.onClick = function () { refresh(true); };
    bFill.onClick = function () {
        var comp = chosenComp();
        if (!comp) { say("Select a comp first (in the list, or open one in the timeline)."); return; }
        var r = workArea(comp);
        eStart.text = String(r[0]); eEnd.text = String(r[1]);
        eOut.text = defaultOutput(comp);
        say("Filled from " + comp.name + ".");
    };
    bOut.onClick = function () {
        var start = eOut.text || (chosenComp() && app.project.file ? defaultOutput(chosenComp()) : "~/render.png");
        var f = File(start.replace("[#####]", "00000")).saveDlg("Render to");
        if (f) eOut.text = f.fsName;
    };
    bMonitor.onClick = function () {
        var url = managerUrl();
        if (!url) { say("Couldn't read manager_url from dropfarm.json."); return; }
        try {
            system.callSystem(isWin ? 'cmd /c start "" "' + url + '"' : 'open "' + url + '"');
        } catch (e) { say("Open " + url + " in your browser."); }
    };

    bSubmit.onClick = function () {
        if (!app.project || !app.project.file) { say("Save the project inside Dropbox first."); return; }
        var comp = chosenComp();
        if (!comp) {
            refresh(false);
            say(dComp.selection && dComp.selection.index ? "That comp no longer exists - pick it again." :
                "No active comp: open one in the timeline, or pick one from the list.");
            return;
        }
        var r = workArea(comp);
        var start = eStart.text.replace(/\s/g, "") || String(r[0]);
        var end = eEnd.text.replace(/\s/g, "") || String(r[1]);
        var output = eOut.text.replace(/^\s+|\s+$/g, "") || defaultOutput(comp);
        if (isNaN(parseInt(start, 10)) || isNaN(parseInt(end, 10)) || parseInt(end, 10) < parseInt(start, 10)) {
            say("Check the frame range."); return;
        }
        say("Saving and submitting " + comp.name + "...");
        try { w.update(); } catch (eU) { /* panels may not support update() */ }
        if (app.project.dirty) {
            try { app.project.save(); } catch (e) { say("Couldn't save the project: " + e); return; }
        }
        var major = parseInt(app.version, 10);
        var lines = [
            "scene=" + app.project.file.fsName,
            "app=aftereffects",
            "app_version=" + (major >= 18 ? major + 2000 : major),
            "target=" + comp.name,
            "start=" + start, "end=" + end, "step=" + (eStep.text || "1"),
            "output=" + output,
            "frame_offset=" + offsetOf(comp),
            "rs_template=" + (dRS.selection && dRS.selection.index ? dRS.selection.text : ""),
            "om_template=" + (dOM.selection && dOM.selection.index ? dOM.selection.text : ""),
            "chunk=" + (eChunk.text || "0"), "priority=" + (ePri.text || "50"), "pool=" + ePool.text,
            "existing=" + (dEx.selection.index ? "skip" : "overwrite"),
            "name=" + app.project.file.displayName.replace(/\.aepx?$/i, "") + " - " + comp.name
        ];
        var stamp = new Date().getTime();
        var tmp = new File(Folder.temp.fsName + "/dropfarm_submit_" + stamp + ".txt");
        tmp.encoding = "UTF-8";
        if (!tmp.open("w")) {
            say("Couldn't write a temporary file. Turn on Settings > Scripting & Expressions > " +
                "Allow Scripts to Write Files and Access Network.");
            return;
        }
        for (var n = 0; n < lines.length; n++) tmp.writeln(lines[n].replace(/[\r\n]/g, " "));
        tmp.close();

        var result;
        try {
            if (isWin) {
                var bat = File(root.fsName + "\\_submit_quiet.bat").fsName;
                result = system.callSystem('cmd /c ""' + bat + '" --args-file "' + tmp.fsName + '" --yes"');
            } else {
                var sh = new File(Folder.temp.fsName + "/dropfarm_submit_" + stamp + ".sh");
                sh.encoding = "UTF-8"; sh.open("w");
                sh.writeln("cd '" + root.fsName.replace(/'/g, "'\\''") + "' && source ./_find_python.sh </dev/null && " +
                           "\"$PY\" submit.py --args-file '" + tmp.fsName.replace(/'/g, "'\\''") + "' --yes 2>&1");
                sh.close();
                result = system.callSystem("/bin/bash '" + sh.fsName.replace(/'/g, "'\\''") + "'");
                sh.remove();
            }
        } catch (e2) {
            say("Couldn't run the submitter: " + e2 + ". Turn on Allow Scripts to Write Files and Access Network.");
            return;
        }
        result = String(result || "");
        var m = result.match(/Submitted job (\d+)/);
        if (m) {
            say("Job " + m[1] + " submitted: " + comp.name + ", frames " + start + "-" + end + ".");
        } else {
            var msg = result.replace(/^\s+|\s+$/g, "");
            say("Submission failed - see the details.");
            alert("Dropfarm submission failed:\n\n" + (msg ? msg.slice(-1500) : "No output from the submitter. " +
                  "Is Python installed, and is the Dropfarm folder synced on this machine?"), "Dropfarm", true);
        }
    };

    refresh(false);
    w.onResizing = w.onResize = function () { this.layout.resize(); };
    if (w instanceof Window) {
        w.center();
        w.show();
    } else {
        w.layout.layout(true);
    }
})(this);
