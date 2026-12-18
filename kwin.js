function report() {
    var w = workspace.activeWindow;
    callDBus("org.voxtype.ActiveWindow", "/ActiveWindow", "org.voxtype.ActiveWindow", "Update",
             w ? w.caption : "", w ? w.resourceClass : "");
}

// Konsole tab switches change the caption, not the active window. Captions of
// other windows (spinners, browser tabs) change often and don't matter.
function wire(w) { w.captionChanged.connect(function () { if (w === workspace.activeWindow) report(); }); }

workspace.windowList().forEach(wire);
workspace.windowAdded.connect(wire);
workspace.windowActivated.connect(report);
report();
